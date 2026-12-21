# 可选：带数据处理依赖的用户代码运行镜像
# 构建：docker build -t llm-sandbox-py:3.12 sandbox_image
# 使用：$env:SANDBOX_IMAGE = "llm-sandbox-py:3.12"
FROM python:3.12-slim

# 版本钉死：镜像漂移会让「实测结果」失效
RUN pip install --no-cache-dir "pandas==2.2.3" "numpy==2.1.3"

# 非 root 用户（uid 与 app/config.py 里的 65534 对齐）
RUN useradd --uid 65534 --no-create-home --shell /usr/sbin/nologin sandbox

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=UTC

WORKDIR /sandbox
USER 65534:65534

# 默认什么都不做：真正的命令由 executor 通过 docker API 传入
CMD ["python", "-I", "-c", "print('sandbox image ready')"]
