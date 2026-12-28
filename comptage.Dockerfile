# Comptage de personnes pour IA-Station (prototype). Construit sur la machine par « ia-comptage construire » :
# PyTorch officiel (le meme que ComfyUI : deja telecharge si les images sont installees) et RF-DETR
# (detecteur de Roboflow, licence Apache 2.0). Les poids sont dans l'image : aucun acces Internet ensuite.
ARG BASE=pytorch/pytorch:2.14.1-cuda13.0-cudnn9-runtime
FROM ${BASE}
ENV PIP_NO_CACHE_DIR=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_BREAK_SYSTEM_PACKAGES=1 HOME=/modeles
RUN pip install rfdetr==1.14.1 opencv-python-headless==5.1.0.95 av==19.1.0 \
 && python -c "from rfdetr import RFDETRLarge, RFDETRMedium; RFDETRMedium(); RFDETRLarge()"
# Position des tetes sur l'image de comptage : Keypoint R-CNN de torchvision (licence BSD)
RUN python -c "from torchvision.models.detection import keypointrcnn_resnet50_fpn as m; m(weights='DEFAULT', progress=False)"
# D-FINE X (licence Apache 2.0), a comparer a RF-DETR sur les images de la station (« ia-comptage comparer »)
RUN pip install transformers==5.27.1 \
 && python -c "from transformers import AutoImageProcessor as P, DFineForObjectDetection as M; d = dict(pretrained_model_name_or_path='ustc-community/dfine-xlarge-obj2coco', revision='15f18d917eaddcedf9e3ffb082adcfb97a0b2d4d'); M.from_pretrained(**d); P.from_pretrained(**d)"
ENV HF_HUB_OFFLINE=1
# 3 : grand detecteur (ia-bascule) et decodage de la video sur la carte (PyAV) ; 4 : image de comptage ; 5 : D-FINE X
LABEL ia.comptage=5
COPY ia-comptage-moteur.py /ia-comptage-moteur.py
ENTRYPOINT ["python", "/ia-comptage-moteur.py"]
CMD ["tourner"]
