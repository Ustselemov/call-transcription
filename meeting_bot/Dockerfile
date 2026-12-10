FROM mcr.microsoft.com/playwright/python:v1.64.1-noble
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HF_HOME=/data/models/hf
WORKDIR /app
COPY meeting_bot/requirements.txt /app/requirements.txt
RUN python -m pip install --no-cache-dir -r /app/requirements.txt && mkdir -p /data/meetings /data/models /home/bms && chown -R 1000:1000 /data /home/bms
ARG BMS_CUDA=0
RUN if [ "$BMS_CUDA" = 1 ]; then python -m pip install --no-cache-dir --retries 4 --timeout 90 ctranslate2==4.9.1 && python -m pip install --no-cache-dir --retries 4 --timeout 90 --target /opt/gpu nvidia-cublas-cu12==12.8.4.1; fi
COPY meeting_bot /app/meeting_bot
COPY checks /app/checks
COPY test_*.py /app/
ENV HOME=/home/bms
USER 1000:1000
RUN python -c "from faster_whisper.audio import decode_audio; samples = decode_audio('/app/meeting_bot/check-speech.webm'); assert samples.size > 16000 and abs(samples).max() > 0.001"
CMD ["python","-m","meeting_bot","worker","--data","/data"]
