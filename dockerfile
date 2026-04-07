FROM python:3.12-alpine

RUN apk add --no-cache ffmpeg

WORKDIR /app

COPY webvideoconcat.py .

RUN pip install flask

CMD ["python", "webvideoconcat.py"]