"""The Kubernetes manifests name things the code also names. Pin them together.

Every one of these is a silent failure if it drifts. A ScaledObject watching a
consumer group nobody joins reads zero lag forever and never scales. A topic
the Job does not create means auto-create-off Kafka drops the publish behind a
clean 201. A worker Deployment with the wrong WORKER_STEP_TYPE consumes a topic
its step type does not live on. None of them would fail `kubectl apply`.
"""

from pathlib import Path

import pytest

import base_worker
from routing import DLQ_TOPIC, TOPIC_FOR_STEP_TYPE

yaml = pytest.importorskip("yaml")

K8S = Path(__file__).resolve().parents[3] / "k8s"


def load_all():
    docs = []
    for path in sorted(K8S.glob("*.yaml")):
        for doc in yaml.safe_load_all(path.read_text()):
            if doc:
                docs.append(doc)
    return docs


def by_kind(kind):
    found = {}
    for doc in load_all():
        if doc["kind"] == kind:
            found[doc["metadata"]["name"]] = doc
    return found


def worker_step_types():
    step_types = {}
    for name, deployment in by_kind("Deployment").items():
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        if "/orchestrator/worker:" in container["image"]:
            for env in container.get("env", []):
                if env["name"] == "WORKER_STEP_TYPE":
                    step_types[name] = env["value"]
    return step_types


def group_for(step_type: str) -> str:
    # The same expression base_worker uses for its default group name.
    return base_worker.CONSUMER_GROUP.replace(base_worker.STEP_TYPE, step_type)


def test_every_step_type_has_a_worker_deployment():
    assert set(worker_step_types().values()) == set(TOPIC_FOR_STEP_TYPE)


def test_the_topic_job_creates_every_topic_the_code_publishes_to():
    script = by_kind("Job")["kafka-topics"]["spec"]["template"]["spec"]["containers"][0]["command"][-1]
    for topic in list(TOPIC_FOR_STEP_TYPE.values()) + [DLQ_TOPIC]:
        assert topic in script, f"{topic} is published to but never created"


def test_each_scaledobject_watches_the_group_and_topic_its_target_consumes():
    step_types = worker_step_types()
    scaled = by_kind("ScaledObject")
    assert scaled, "no autoscaling defined"
    for name, obj in scaled.items():
        target = obj["spec"]["scaleTargetRef"]["name"]
        step_type = step_types[target]
        trigger = obj["spec"]["triggers"][0]["metadata"]
        assert trigger["consumerGroup"] == group_for(step_type), name
        assert trigger["topic"] == TOPIC_FOR_STEP_TYPE[step_type], name


def test_no_scaledobject_asks_for_more_replicas_than_partitions():
    # Kafka gives each partition to one consumer per group; replicas past the
    # partition count hold nothing and only add rebalances.
    script = by_kind("Job")["kafka-topics"]["spec"]["template"]["spec"]["containers"][0]["command"][-1]
    partitions = int(script.split("--partitions")[1].split()[0])
    for name, obj in by_kind("ScaledObject").items():
        assert obj["spec"]["maxReplicaCount"] <= partitions, name


def test_the_consumer_group_naming_assumption_still_holds():
    # group_for() assumes the default group is built from the step type. If
    # that changes, the tests above would compare against a made-up name.
    assert base_worker.STEP_TYPE in base_worker.CONSUMER_GROUP


def test_kafka_is_reachable_from_kedas_namespace():
    # KEDA dials Kafka from the keda namespace. A short Service name resolves
    # only inside orchestrator, so the scaler fails with "no such host" and
    # never creates its HPA. Kafka's advertised listener has to be the full
    # name too: clients reconnect to whatever it advertises after bootstrap.
    full = ".orchestrator.svc.cluster.local:"
    for name, obj in by_kind("ScaledObject").items():
        assert full in obj["spec"]["triggers"][0]["metadata"]["bootstrapServers"], name
    kafka = by_kind("Deployment")["kafka"]["spec"]["template"]["spec"]["containers"][0]
    advertised = ""
    for env in kafka["env"]:
        if env["name"] == "KAFKA_ADVERTISED_LISTENERS":
            advertised = env["value"]
    assert full in advertised
