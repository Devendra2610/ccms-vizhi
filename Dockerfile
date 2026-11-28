FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONIOENCODING=utf-8
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# train the e-filing router at build time so start-up is quick
# and run its 5-fold evaluation then too: the free instance's CPU is far too small to do it while serving
RUN python -c "from ai_service import router_model as m; m.save(m.train())" \
 && python -c "import json; from ai_service import router_model as m; json.dump(m.evaluate(), open(m.EVAL_PATH, 'w'))"
ENV MIDDLEWARE_URL=http://127.0.0.1:8025 AI_SERVICE_URL=http://127.0.0.1:8100 FAIL_RATE=0.05
EXPOSE 8000
CMD ["sh", "start.sh"]
