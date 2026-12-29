"""The k3s baseline protects Redis's session and job state at its boundary."""

import os
from pathlib import Path
import subprocess
from urllib.parse import urlsplit

import yaml


MANIFESTS = Path(__file__).resolve().parents[2] / "deploy" / "k3s"


def load(name):
    return list(yaml.safe_load_all((MANIFESTS / name).read_text()))


def test_redis_and_both_clients_share_secret_credentials():
    secret = load("01-secrets.example.yaml")[0]
    config = load("02-config.yaml")[0]
    assert "REDIS_URL" not in config["data"]
    assert urlsplit(secret["stringData"]["REDIS_URL"]).password == secret["stringData"]["REDIS_PASSWORD"]
    for name in ("06-backend.yaml", "07-worker.yaml"):
        client = load(name)[0]["spec"]["template"]["spec"]["containers"][0]
        assert {"secretRef": {"name": "raven-secrets"}} in client["envFrom"]
    redis = load("05-redis.yaml")[0]["spec"]["template"]["spec"]["containers"][0]
    env = {entry["name"]: entry["valueFrom"]["secretKeyRef"] for entry in redis["env"]}
    expected = {"name": "raven-secrets", "key": "REDIS_PASSWORD"}
    assert env["REDIS_PASSWORD"] == env["REDISCLI_AUTH"] == expected
    assert redis["command"] == ["sh", "-ec"]
    assert '--requirepass "$REDIS_PASSWORD"' in redis["args"][0]
    assert redis["readinessProbe"]["exec"]["command"] == ["redis-cli", "ping"]
    assert redis["volumeMounts"] == [{"name": "data", "mountPath": "/data"}]


def test_empty_password_fails_before_redis_can_start():
    redis = load("05-redis.yaml")[0]["spec"]["template"]["spec"]["containers"][0]
    result = subprocess.run(
        [*redis["command"], redis["args"][0]],
        env={**os.environ, "REDIS_PASSWORD": ""}, capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert "Set a nonempty Redis password" in result.stderr


def test_redis_ingress_allows_only_same_namespace_backend_and_worker():
    policy = next(doc for doc in load("05-redis.yaml") if doc["kind"] == "NetworkPolicy")
    assert policy["metadata"]["namespace"] == "raven-ledger"
    assert policy["spec"] == {
        "podSelector": {"matchLabels": {"app": "redis"}},
        "policyTypes": ["Ingress"],
        "ingress": [{
            "from": [
                {"podSelector": {"matchLabels": {"app": "backend"}}},
                {"podSelector": {"matchLabels": {"app": "worker"}}},
            ],
            "ports": [{"protocol": "TCP", "port": 6379}],
        }],
    }
