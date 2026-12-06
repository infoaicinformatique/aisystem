# ComfyUI pour IA-Station (generation d'images sur la carte graphique). Construit sur la machine par
# « ia-images » : aucune image tierce, seulement PyTorch officiel et le code de ComfyUI a la version fixee.
#   docker build -f comfyui.Dockerfile --build-arg COMFYUI_VERSION=v0.47.2 -t ia-station/comfyui:v0.47.2 .
ARG BASE=pytorch/pytorch:2.14.1-cuda13.0-cudnn9-runtime
FROM ${BASE}
ARG COMFYUI_VERSION=v0.47.2
# PIP_BREAK_SYSTEM_PACKAGES : les images PyTorch recentes marquent leur Python « externally-managed »
# (PEP 668) ; dans ce conteneur jetable on installe a cote de leur PyTorch, sans environnement virtuel.
ENV PIP_NO_CACHE_DIR=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_BREAK_SYSTEM_PACKAGES=1 HOME=/tmp
WORKDIR /comfyui
# Code de ComfyUI a la version demandee (archive de l'etiquette publiee sur GitHub)
RUN python -c "import io, tarfile, urllib.request; \
d = urllib.request.urlopen('https://codeload.github.com/Comfy-Org/ComfyUI/tar.gz/refs/tags/${COMFYUI_VERSION}', timeout=300).read(); \
t = tarfile.open(fileobj=io.BytesIO(d)); racine = t.getmembers()[0].name.split('/')[0]; \
[setattr(m, 'name', m.name[len(racine) + 1:]) for m in t.getmembers()]; \
t.extractall('/comfyui', members=[m for m in t.getmembers() if m.name], filter='data')" \
 && test -f main.py
# Dependances, sans toucher au PyTorch de l'image (compile pour CUDA 13 et les RTX 50xx)
RUN grep -viE '^(torch|torchvision|torchaudio)([<>=~ ]|$)' requirements.txt > /tmp/requirements.txt \
 && pip install -r /tmp/requirements.txt \
 && python -c "import torch; print('PyTorch', torch.__version__, 'CUDA', torch.version.cuda)"
# Utilisateur sans privileges (uid 1000, proprietaire des dossiers montes depuis /opt/ia/comfyui)
RUN (id -u 1000 >/dev/null 2>&1 || useradd -u 1000 -m -s /usr/sbin/nologin comfy) \
 && mkdir -p models output input user temp custom_nodes \
 && chown -R 1000:1000 /comfyui
USER 1000
EXPOSE 8188
ENTRYPOINT ["python", "main.py"]
CMD ["--listen", "127.0.0.1", "--port", "8188"]
