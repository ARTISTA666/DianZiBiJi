FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        curl \
        libglib2.0-0 \
        libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN pip install --no-cache-dir \
        -i https://pypi.tuna.tsinghua.edu.cn/simple \
        --trusted-host pypi.tuna.tsinghua.edu.cn \
        rapidocr \
        onnxruntime \
        opencv-python-headless \
        pillow

# Pre-download PP-OCRv6 ONNX models (~30MB) during build so runtime is 100% offline.
RUN python -c "from rapidocr import RapidOCR; RapidOCR()" \
    && chmod -R a+rX /usr/local/lib/python3.12/site-packages/rapidocr

COPY server.py /app/server.py

RUN useradd --system --uid 10002 --user-group --home-dir /app ocr \
    && chown -R ocr:ocr /app

USER ocr

EXPOSE 8090

CMD ["python", "/app/server.py"]
