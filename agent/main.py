import asyncio
import hmac
import logging
import os
import re
from pathlib import Path

import truststore

# use the OS cert store because antivirus tools intercept https and the bundled certs reject them
truststore.inject_into_ssl()

from dotenv import load_dotenv
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException

load_dotenv()

from agent.brief import build_brief
from agent.diagnosis import CulpritRanker
from agent.github_client import GitHubClient, make_commit_source
from agent.impact import ImpactEstimator
from agent.incidents import IncidentStore
from agent.models import AlertmanagerWebhook
from agent.postmortem import PostmortemWriter
from agent.runbooks import RunbookIndex

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("agent")

# how many newest commits get their full diff sent to the llm and how much of each
DIFF_FETCH_LIMIT = int(os.environ.get("DIFF_FETCH_LIMIT", "8"))
DIFF_MAX_CHARS = int(os.environ.get("DIFF_MAX_CHARS", "3000"))


def create_app(
    data_dir: Path | None = None,
    github: GitHubClient | None = None,
    ranker: CulpritRanker | None | str = "auto",
    runbooks: RunbookIndex | None = None,
    impact: ImpactEstimator | None = None,
    postmortems: PostmortemWriter | None = None,
    webhook_token: str | None = "auto",
) -> FastAPI:
    app = FastAPI(title="commit-flagger-agent")
    store = IncidentStore(data_dir) if data_dir else IncidentStore()
    gh = github or make_commit_source()
    log.info("commit source: %s", gh.repo)
    rb = runbooks or RunbookIndex()
    imp = impact or ImpactEstimator()
    pm = postmortems or PostmortemWriter()
    if ranker == "auto":
        ranker = CulpritRanker() if os.environ.get("LLM_API_KEY") else None
    if webhook_token == "auto":
        webhook_token = os.environ.get("WEBHOOK_TOKEN") or None
    if not webhook_token:
        log.warning("webhook authentication disabled - set WEBHOOK_TOKEN to require a bearer token on /webhook/alertmanager")
    app.state.store = store
    # concurrent incidents must not stampede the free tier llm
    llm_slot = asyncio.Semaphore(1)

    async def investigate(incident_id: str, group_key: str, alert: dict):
        commits = None
        err = ""
        # transient network blips should not kill the whole investigation
        for attempt in range(3):
            try:
                commits = await gh.recent_commits()
                break
            except Exception as e:
                err = f"{type(e).__name__} {e}".strip()
                log.warning("[%s] commit fetch attempt %d failed: %s", incident_id, attempt + 1, err)
                await asyncio.sleep(5)
        if commits is None:
            # the incident log still has the alert even if github stays down
            store.log_step(incident_id, "commits_fetch_failed", {"error": err}, group_key)
            return
        store.log_step(incident_id, "commits_fetched", {"repo": gh.repo, "commits": commits}, group_key)
        log.info("[%s] fetched %d recent commits from %s", incident_id, len(commits), gh.repo)

        if not commits:
            store.log_step(incident_id, "ranking_skipped", {"reason": "no commits to rank"}, group_key)
            return

        if ranker is None:
            store.log_step(incident_id, "ranking_skipped", {"reason": "no llm api key"}, group_key)
            return

        diffs = {}
        for c in commits[:DIFF_FETCH_LIMIT]:
            try:
                diffs[c["sha"]] = await gh.commit_diff(c["sha"], max_chars=DIFF_MAX_CHARS)
            except Exception as e:
                # one bad diff should not sink the whole ranking so skip it and keep the rest
                log.warning("[%s] diff fetch failed for %s: %s", incident_id, c["sha"], e)

        result = None
        err = ""
        # free tier llms throw transient 503s so back off and retry before giving up
        for attempt in range(3):
            try:
                async with llm_slot:
                    result = await ranker.rank(alert, commits, diffs)
                break
            except Exception as e:
                err = f"{type(e).__name__} {e}".strip()
                log.warning("[%s] ranking attempt %d failed: %s", incident_id, attempt + 1, err)
                await asyncio.sleep(10 * (attempt + 1))
        if result is None:
            store.log_step(incident_id, "ranking_failed", {"error": err}, group_key)
            return

        store.log_step(incident_id, "culprits_ranked", result, group_key)
        top = result["suspects"][0].get("sha", "none") if result.get("suspects") else "none"
        log.info("[%s] culprit ranking done, top suspect: %s", incident_id, top)

        query = " ".join([
            alert.get("alertname", ""),
            alert.get("labels", {}).get("failure_class", ""),
            alert.get("annotations", {}).get("summary", ""),
            result.get("assessment", ""),
        ])
        matched = rb.match(query)
        if matched:
            store.log_step(incident_id, "runbook_matched", {"runbook": matched["runbook"], "score": matched["score"]}, group_key)

        estimate = await imp.estimate(alert)
        if estimate:
            store.log_step(incident_id, "impact_estimated", estimate, group_key)

        brief = build_brief(alert, result, gh.repo, runbook=matched, impact=estimate)
        store.log_step(incident_id, "brief_posted", {"text": brief}, group_key)
        log.info("[%s] incident brief:\n%s", incident_id, brief)

    def require_webhook_auth(authorization: str | None = Header(default=None)):
        if not webhook_token:
            return
        expected = f"Bearer {webhook_token}"
        # constant-time compare so a wrong token can't be guessed from timing
        if not authorization or not hmac.compare_digest(authorization.encode("utf-8"), expected.encode("utf-8")):
            raise HTTPException(status_code=401, detail="invalid or missing webhook token")

    @app.post("/webhook/alertmanager")
    async def alertmanager_webhook(payload: AlertmanagerWebhook, background: BackgroundTasks, _auth: None = Depends(require_webhook_auth)):
        # respond fast since alertmanager retries anything that is not a quick 2xx
        was_open = payload.groupKey in store.open_incidents
        incident_id = store.record(payload)
        if incident_id:
            log.info("[%s] %s: %s", incident_id, payload.status, payload.groupLabels.get("alertname", "?"))
        else:
            log.warning("no-op %s notification for group %s", payload.status, payload.groupKey)

        if incident_id and payload.status == "firing" and not was_open:
            stamps = [a.startsAt for a in payload.alerts if a.startsAt]
            alert = {
                "alertname": payload.groupLabels.get("alertname", ""),
                "labels": payload.commonLabels,
                "annotations": payload.commonAnnotations,
                "starts_at": max(stamps).isoformat() if stamps else "",
            }
            background.add_task(investigate, incident_id, payload.groupKey, alert)
        return {"incident": incident_id, "status": payload.status}

    def load_incident(incident_id: str) -> list[dict]:
        # the id becomes a filename so only the shape our store generates is allowed
        if not re.fullmatch(r"inc-[0-9]{8}-[0-9]{6}-[0-9a-f]{6}", incident_id):
            raise HTTPException(status_code=404, detail="unknown incident")
        events = store.events(incident_id)
        if not events:
            raise HTTPException(status_code=404, detail="unknown incident")
        return events

    @app.get("/incidents")
    def incidents(status: str | None = None):
        rows = store.summary()
        if status:
            rows = [r for r in rows if r["status"] == status]
        return rows

    @app.get("/stats")
    def stats():
        rows = store.summary()
        by_failure_class = {}
        for r in rows:
            key = r.get("failure_class") or "unknown"
            by_failure_class[key] = by_failure_class.get(key, 0) + 1
        return {
            "total": len(rows),
            "open": sum(1 for r in rows if r["status"] == "open"),
            "resolved": sum(1 for r in rows if r["status"] == "resolved"),
            "by_failure_class": by_failure_class,
        }

    @app.get("/incidents/{incident_id}")
    def incident_detail(incident_id: str):
        return {"incident": incident_id, "events": load_incident(incident_id)}

    @app.post("/incidents/{incident_id}/resolve")
    async def resolve(incident_id: str):
        load_incident(incident_id)
        closed_now = store.resolve_manual(incident_id)
        existing = pm.out_dir / f"{incident_id}.md"
        if not closed_now and existing.exists():
            # already resolved and written so do not burn another llm call
            return {"incident": incident_id, "closed_now": False, "postmortem": str(existing)}
        async with llm_slot:
            path = await pm.write(incident_id, store.events(incident_id))
        store.log_step(incident_id, "postmortem_written", {"path": path.name})
        log.info("[%s] resolved, postmortem at %s", incident_id, path)
        return {"incident": incident_id, "closed_now": closed_now, "postmortem": str(path)}

    @app.get("/")
    def root():
        return {
            "service": "commit-flagger-agent",
            "endpoints": ["/health", "/incidents", "/incidents/{id}", "/incidents/{id}/resolve", "/webhook/alertmanager"],
        }

    @app.get("/health")
    def health():
        return {
            "ok": True,
            "commit_source": gh.repo,
            "diagnosis": "enabled" if ranker else "disabled",
            "webhook_auth": "enabled" if webhook_token else "disabled",
        }

    return app


app = create_app()
