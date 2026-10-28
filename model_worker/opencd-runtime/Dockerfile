# Deployment-time build only. Worker never builds from uploaded model code.
# build_opencd_runtime.py verifies this local tag's immutable ID before build.
FROM rs-runtime:torch2.7.1-cu128-v1
USER root
COPY requirements.txt fix_mmcv_ext.py patch_mmseg.py /opt/opencd-runtime/
RUN PIP_NO_INDEX=0 python -m pip install --no-cache-dir -r /opt/opencd-runtime/requirements.txt
# mmcv-lite's wheel declares opencv-python, whose cv2 binary links these libs.
# Keep exactly one cv2 distribution rather than overlaying a headless wheel.
RUN sed -i -e 's|http://archive.ubuntu.com|https://archive.ubuntu.com|g' \
           -e 's|http://security.ubuntu.com|https://security.ubuntu.com|g' /etc/apt/sources.list \
    && apt-get -o Acquire::Retries=3 update \
    && apt-get -o Acquire::Retries=3 install -y --no-install-recommends libgl1 libglib2.0-0 libxcb1 \
    && rm -rf /var/lib/apt/lists/*
RUN python /opt/opencd-runtime/patch_mmseg.py \
    && python /opt/opencd-runtime/fix_mmcv_ext.py \
    && python -m pip check
USER 65534:65534
