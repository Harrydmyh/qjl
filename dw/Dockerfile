FROM python:3.11-slim

WORKDIR /app
ENV TZ=Asia/Shanghai PYTHONUNBUFFERED=1

RUN ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

COPY dw/requirements.txt /app/dw/requirements.txt
RUN pip install --no-cache-dir -r /app/dw/requirements.txt

COPY dw /app/dw

RUN mkdir -p /app/logs

CMD ["python", "-m", "dw.scheduler"]
