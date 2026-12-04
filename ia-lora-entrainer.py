#!/usr/bin/env python3
"""Entrainement d'un adaptateur LoRA (dans le conteneur ia-lora, lance par ia-lora ; ne pas appeler a la main).

Reglages : /sortie/reglages.json (base, donnees, epoques, rang, taux, contexte, qlora).
Donnees  : /donnees/exemples.jsonl, une ligne par exemple : {"messages": [...]} (conversations)
           ou {"text": "..."} (textes : style, vocabulaire, connaissances).
Sortie   : /sortie/adaptateur (poids LoRA, format PEFT, lisible par vLLM) et /sortie/progression.json.

QLoRA (modele de base charge en 4 bits) au-dela de ~16 milliards de parametres : un modele de 32 milliards
tient alors sur les deux RTX 5090. Seules les projections de l'attention et des MLP sont adaptees (ce que
vLLM sait appliquer, y compris sur un modele servi en FP8 ou en 4 bits).
"""
import json
import math
import os
import sys
import time

SORTIE = os.environ.get("IA_LORA_SORTIE", "/sortie")
DONNEES = os.environ.get("IA_LORA_DONNEES", "/donnees/exemples.jsonl")
CIBLES = ("q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj",
          "qkv_proj", "gate_up_proj", "query_key_value", "dense", "fc1", "fc2")
DEBUT = time.time()


def progression(**valeurs):
    valeurs.setdefault("mise_a_jour", time.strftime("%Y-%m-%d %H:%M:%S"))
    valeurs.setdefault("ecoule_s", int(time.time() - DEBUT))
    tmp = f"{SORTIE}/progression.json.tmp"
    with open(tmp, "w") as f:
        json.dump(valeurs, f, ensure_ascii=False)
    os.replace(tmp, f"{SORTIE}/progression.json")


def charger_exemples():
    exemples = []
    with open(DONNEES, encoding="utf-8") as f:
        for ligne in f:
            ligne = ligne.strip()
            if ligne:
                exemples.append(json.loads(ligne))
    if not exemples:
        sys.exit("Aucun exemple.")
    return exemples


def modules_cibles(modele):
    import torch.nn as nn
    presents = set()
    for nom, module in modele.named_modules():
        fin = nom.rsplit(".", 1)[-1]
        if fin in CIBLES and (isinstance(module, nn.Linear) or type(module).__name__.startswith("Linear")):
            if "vision" in nom or "visual" in nom or "audio" in nom:
                continue   # modeles multimodaux : seule la partie texte est adaptee
            presents.add(fin)
    if not presents:
        sys.exit("Aucune couche adaptable trouvée dans ce modèle.")
    return sorted(presents)


def main():
    import torch
    from datasets import Dataset
    from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
    from transformers import AutoModelForCausalLM, AutoTokenizer, TrainerCallback
    from trl import SFTConfig, SFTTrainer

    with open(f"{SORTIE}/reglages.json") as f:
        r = json.load(f)
    progression(etat="chargement", message="Chargement du modèle de base...")
    exemples = charger_exemples()
    conversations = "messages" in exemples[0]
    jeu = Dataset.from_list([{"messages": e["messages"]} if conversations else {"text": e["text"]} for e in exemples])

    gpu = torch.cuda.is_available()
    options = {"dtype": torch.bfloat16 if gpu else torch.float32}
    if gpu:
        options["device_map"] = "auto"   # reparti sur les cartes disponibles
        # marge pour les activations sur chaque carte
        options["max_memory"] = {i: f"{int(torch.cuda.get_device_properties(i).total_memory / 2**30) - 6}GiB"
                                 for i in range(torch.cuda.device_count())}
    if r.get("qlora") and gpu:
        from transformers import BitsAndBytesConfig
        options["quantization_config"] = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                                                             bnb_4bit_compute_dtype=torch.bfloat16,
                                                             bnb_4bit_use_double_quant=True)
    jetons = AutoTokenizer.from_pretrained(r["base"])
    if jetons.pad_token is None:
        jetons.pad_token = jetons.eos_token
    modele = AutoModelForCausalLM.from_pretrained(r["base"], **options)
    if r.get("qlora") and gpu:
        modele = prepare_model_for_kbit_training(modele, use_gradient_checkpointing=True)
    cibles = modules_cibles(modele)
    lora = LoraConfig(r=r["rang"], lora_alpha=r["rang"] * 2, lora_dropout=0.05, target_modules=cibles,
                      bias="none", task_type="CAUSAL_LM")
    modele = get_peft_model(modele, lora)
    entrainables, total = modele.get_nb_trainable_parameters()

    lot, accumulation = 1, max(1, min(16, int(r.get("accumulation", 8))))
    etapes = max(1, math.ceil(len(jeu) / (lot * accumulation)) * int(r["epoques"]))

    class Suivi(TrainerCallback):
        def on_log(self, args, state, control, logs=None, **kw):
            logs = logs or {}
            fait = state.global_step / max(1, state.max_steps)
            reste = (time.time() - DEBUT) / fait * (1 - fait) if fait > 0.02 else None
            pertes = [h["loss"] for h in state.log_history if "loss" in h]
            progression(etat="entrainement", etape=state.global_step, etapes=state.max_steps,
                        epoque=round(state.epoch or 0, 2), perte=logs.get("loss", pertes[-1] if pertes else None),
                        perte_depart=pertes[0] if pertes else None, reste_s=int(reste) if reste else None,
                        exemples=len(jeu), cibles=cibles, parametres_entraines=entrainables)

    config = SFTConfig(output_dir=f"{SORTIE}/travail", num_train_epochs=r["epoques"], per_device_train_batch_size=lot,
                       gradient_accumulation_steps=accumulation, learning_rate=r["taux"], lr_scheduler_type="cosine",
                       warmup_steps=max(1, etapes // 30), logging_steps=1 if etapes < 50 else 5, save_strategy="no", report_to=[],
                       bf16=gpu, gradient_checkpointing=gpu, max_length=r["contexte"], packing=not conversations,
                       optim="paged_adamw_8bit" if gpu else "adamw_torch", seed=42,
                       dataloader_num_workers=0, use_cpu=not gpu)
    entraineur = SFTTrainer(model=modele, args=config, train_dataset=jeu, processing_class=jetons)
    progression(etat="entrainement", etape=0, etapes=etapes, exemples=len(jeu), cibles=cibles,
                parametres_entraines=entrainables, message=f"{entrainables / 1e6:.0f} M paramètres entraînés sur {total / 1e9:.1f} G")
    resultat = entraineur.train()
    modele.save_pretrained(f"{SORTIE}/adaptateur")   # poids LoRA seulement (jamais les embeddings)
    pertes = [h["loss"] for h in entraineur.state.log_history if "loss" in h]
    progression(etat="termine", etape=entraineur.state.global_step, etapes=entraineur.state.global_step,
                perte=pertes[-1] if pertes else resultat.training_loss, perte_depart=pertes[0] if pertes else None,
                perte_moyenne=resultat.training_loss, exemples=len(jeu), cibles=cibles, parametres_entraines=entrainables)


if __name__ == "__main__":
    try:
        main()
    except SystemExit as e:
        if e.code not in (None, 0):
            progression(etat="echec", message=str(e.code))
        raise
    except BaseException as e:
        message = f"{type(e).__name__}: {e}"
        if "out of memory" in message.lower():
            message = "Mémoire graphique insuffisante : réduisez la longueur des exemples (contexte) ou le rang."
        progression(etat="echec", message=message[:800])
        raise
