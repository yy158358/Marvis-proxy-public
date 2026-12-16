# marvis-proxy 容器镜像（arm64 / amd64 同一个文件）
#
#   arm64（原生，推荐）：
#     docker build -f deploy/docker/Dockerfile -t marvis-proxy:0.3.0 .
#   amd64：同一个文件，直接构建即可（容器内用仓库随包的静态 qemu 出票，不装系统包）
#     docker build -f deploy/docker/Dockerfile -t marvis-proxy:0.3.0 .
#
# 为什么两种架构都能用同一个镜像：
#   出票要加载 aarch64 的 libqimei.so。arm64 机器直接加载；x86_64 机器加载不了
#   同架构的 .so，用仓库随包的静态 qemu（tools/qemu/qemu-aarch64）+ aarch64 glibc
#   去跑 aarch64 出票小程序（tools/bionic_shim/mint_uk）。
#   所以两种架构都不需要 apt 装 qemu，也不需要 root。
#
# 镜像里不放 gcc：tools/bionic_shim/*.so 是随仓库分发的垫片，实测在 glibc 上能直接加载。

# 基础镜像默认走 Docker Hub；CI 传 --build-arg BASE=mirror.gcr.io/library/python:3.12-slim
# 绕开匿名拉取的 IP 限流（构建产物一致，只是从哪个镜像站取）。
ARG BASE=python:3.12-slim
FROM ${BASE}

ENV PYTHONUNBUFFERED=1 \
    MARVIS_HOST=0.0.0.0 \
    MARVIS_PORT=8088 \
    MARVIS_SHIM_DIR=/app/tools/bionic_shim

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
# config.json 由 .dockerignore 排除：镜像里不带任何设备指纹/管理口令，
# 启动时入口脚本按环境变量生成，或由你把宿主机的文件显式挂进来。
COPY . /app

# 非 root 运行：入口脚本要写 data/、logs/ 和（没有绑定时）config.json，所以这几处归它所有。
RUN python3 -m compileall -q core cap api maintenance tools >/dev/null \
 && chmod +x deploy/docker/entrypoint.sh \
 && useradd -u 10001 -U -M -s /usr/sbin/nologin marvis \
 && mkdir -p /app/data /app/logs \
 && chown -R marvis:marvis /app

USER marvis

VOLUME ["/app/data"]
EXPOSE 8088

HEALTHCHECK --interval=30s --timeout=3s --start-period=20s --retries=3 \
  CMD curl -fsS "http://127.0.0.1:${MARVIS_PORT:-8088}/health" >/dev/null || exit 1

ENTRYPOINT ["/app/deploy/docker/entrypoint.sh"]
