import requests
from flask import Flask

app = Flask(__name__)


@app.get("/status")
def status():
    return {"upstream": requests.get("https://example.com/health", timeout=5).status_code}
