FROM python:3.12-slim

ENV TZ=Africa/Cairo \
    BOT_TIMEZONE=Africa/Cairo \
    PYTHONUNBUFFERED=1

WORKDIR /app

# مكتبات النظام اللي Pillow محتاجها لتشكيل النص العربي صح (libraqm)
# + tzdata لضبط توقيت مصر (Africa/Cairo) طوال السنة (توقيت شتوي وصيفي)
RUN apt-get update && apt-get install -y --no-install-recommends \
        libraqm0 libfribidi0 libharfbuzz0b tzdata \
    && ln -snf /usr/share/zoneinfo/Africa/Cairo /etc/localtime \
    && echo "Africa/Cairo" > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# restart: unless-stopped في docker-compose = يفضل شغال مدى الحياة
CMD ["python", "-u", "bot.py"]
