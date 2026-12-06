import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

from facturas.jobs import LostLease
from facturas.models import Decision, Resultado
from facturas.worker import Worker


class Message:
    def __init__(self, body=None):
        self.body = body if body is not None else json.dumps({
            "event_id": str(uuid4()), "tenant_id": str(uuid4()),
            "job_id": str(uuid4()), "event_type": "job.accepted", "schema_version": 1,
        }).encode()
        self.processed = False
        self.actions = []

    async def ack(self):
        self.actions.append("ack")
        self.processed = True

    async def reject(self, requeue=False):
        self.actions.append(("reject", requeue))
        self.processed = True


class Repository:
    def __init__(self, message, *, claim=True, status="COMPLETED", commit_error=False, lease=True):
        self.message = message
        self.claimable = claim
        self.status = status
        self.commit_error = commit_error
        self.lease = lease
        self.commits = []
        self.releases = []
        self.claims = []

    async def claim(self, *args, **kwargs):
        self.claims.append(kwargs.get("checkpointed"))
        return SimpleNamespace() if self.claimable else None

    async def disposition(self, *args):
        return self.status

    async def heartbeat(self, *args):
        return self.lease

    async def release_after_failure(self, job, error_code="LOCAL_STAGE_FAILED"):
        assert not self.message.actions
        self.releases.append(error_code)
        return "RETRY_PENDING"

    async def complete(self, job, status, result, error_code=None):
        assert not self.message.actions
        if self.commit_error:
            raise LostLease()
        self.commits.append((status, result, error_code))


async def process(job):
    return Resultado(archivo="fixture.pdf", sha256="a"*64, metodo_texto="nativo",
                     texto="private text", decision=Decision.AUTOMATICO)


def test_ack_after_commit_and_review_gate():
    async def scenario():
        message = Message()
        repo = Repository(message)
        await Worker(repo, process).handle(message)
        assert message.actions == ["ack"]
        status, result, error = repo.commits[0]
        assert status == "REVIEW_REQUIRED"
        assert result["decision"] == "revision"
        assert result["cobro"] is None
        assert "texto" not in result

    asyncio.run(scenario())


def test_commit_failure_never_acks():
    async def scenario():
        message = Message()
        repo = Repository(message, commit_error=True)
        await Worker(repo, process).handle(message)
        assert message.actions == [("reject", False)]
        assert not repo.commits

    asyncio.run(scenario())


def test_duplicate_terminal_message():
    async def scenario():
        message = Message()
        repo = Repository(message, claim=False)
        async def must_not_run(job):
            raise AssertionError("duplicate executed")
        await Worker(repo, must_not_run).handle(message)
        assert message.actions == ["ack"]
        assert not repo.commits

    asyncio.run(scenario())


def test_lost_lease_cancels_processing():
    async def scenario():
        message = Message()
        repo = Repository(message, lease=False)
        cancelled = asyncio.Event()
        async def slow(job):
            try:
                await asyncio.sleep(10)
            finally:
                cancelled.set()
        await Worker(repo, slow, lease_seconds=1, heartbeat_seconds=.01).handle(message)
        assert cancelled.is_set()
        assert message.actions == [("reject", False)]
        assert not repo.commits

    asyncio.run(scenario())


def test_invalid_notification_goes_to_dead_letter():
    async def scenario():
        message = Message(b"invalid")
        await Worker(Repository(message), process).handle(message)
        assert message.actions == [("reject", False)]

    asyncio.run(scenario())


class Checkpointed:
    durable_checkpoints = True

    def __init__(self, error):
        self.error = error

    async def __call__(self, job):
        raise self.error


def test_checkpointed_failure_is_released_by_database_policy():
    async def scenario():
        for error in (RuntimeError("local"), TimeoutError()):
            message = Message()
            repo = Repository(message)
            await Worker(repo, Checkpointed(error)).handle(message)
            assert repo.claims == [True]
            assert repo.releases == ["LOCAL_STAGE_FAILED"]
            assert not repo.commits
            assert message.actions == ["ack"]

    asyncio.run(scenario())


def test_unchecked_processor_failure_stays_conservative():
    async def scenario():
        message = Message()
        repo = Repository(message)
        async def fails(job):
            raise RuntimeError("unknown side effects")
        await Worker(repo, fails).handle(message)
        assert repo.claims == [False]
        assert not repo.releases
        assert repo.commits == [("REVIEW_REQUIRED", None, "PROCESSING_UNCERTAIN")]
        assert message.actions == ["ack"]

    asyncio.run(scenario())


def test_lost_lease_during_release_never_acks():
    async def scenario():
        message = Message()
        repo = Repository(message)
        async def lost(job, error_code=None):
            raise LostLease()
        repo.release_after_failure = lost
        await Worker(repo, Checkpointed(RuntimeError())).handle(message)
        assert message.actions == [("reject", False)]

    asyncio.run(scenario())
