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
# 3 : grand detecteur (ia-bascule) et decodage de la video sur la carte (PyAV) ; 4 : image de comptage
LABEL ia.comptage=4
COPY ia-comptage-moteur.py /ia-comptage-moteur.py
ENTRYPOINT ["python", "/ia-comptage-moteur.py"]
CMD ["tourner"]
