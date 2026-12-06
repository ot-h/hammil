FROM python:3.12-slim
# ffmpeg لدمج الصورة والصوت، وdeno عشان يوتيوب يعطي أعلى الجودات
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

# نشغّل الخادم بمستخدم عادي مو root
RUN useradd -m -u 1000 user
USER user
ENV HOME=/home/user PATH=/home/user/venv/bin:$PATH PORT=7860
RUN python -m venv /home/user/venv
WORKDIR /home/user/app

COPY --chown=user requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=user server.py .
COPY --chown=user static ./static

EXPOSE 7860
# نحدّث yt-dlp عند كل تشغيل لأن المنصات تغيّر طريقتها باستمرار
CMD pip install -q -U "yt-dlp[default,curl-cffi]" ; python server.py
