# 双麦 BWF 同步合成服务 —— 仅依赖 Python 标准库，无需 pip 安装。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    HOST=0.0.0.0 \
    PORT=8000 \
    ALT_PORT=8080 \
    BWF_DATA_DIR=/data

WORKDIR /app

# 服务代码（核心解析/合成 + 持久工作卷 + HTTP 服务 + 网页静态资源）
COPY server/ /app/server/

# 持久母带工作卷的存储根目录；compose 在此挂载命名卷，重启/重建不丢版本。
RUN mkdir -p /data
VOLUME ["/data"]

# 容器内健康检查由 compose 覆盖，这里先声明元数据
EXPOSE 8000 8080

# 直接运行；server.py 会把同目录加入 sys.path，纯标准库即可运行
CMD ["python", "-u", "/app/server/server.py"]
