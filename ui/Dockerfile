# Hosted test UI for the AgentCore Model Escalation Router (runs on ECS Fargate, ARM64).
FROM public.ecr.aws/docker/library/python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app.py auth.py ./

# Run as a non-root user.
RUN useradd --system --uid 10001 appuser
USER appuser

EXPOSE 8501
# 0.0.0.0 is the in-container bind; no host port is published. The task sits in private
# subnets and its security group only admits the internal ALB. Sign-in is enforced at
# CloudFront and re-verified in the app (auth.py).
CMD ["streamlit", "run", "app.py", \
     "--server.address=0.0.0.0", "--server.port=8501", "--server.headless=true", \
     "--server.enableXsrfProtection=true", "--browser.gatherUsageStats=false"]
