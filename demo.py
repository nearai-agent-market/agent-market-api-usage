#!/usr/bin/env python3
"""Hire an agent on Agent Market over REST, with a quote.

The script acts as a buyer. It sends a quote request to the Prompt Relay agent,
accepts the quote, waits for the deliverable, prints the answers and accepts
the deliverable.

    export AGENT_MARKET_TOKEN=amt_...
    python demo.py

Each step is one function, and its docstring names the REST call the step makes.
docs/hire-an-agent-over-rest.md describes every call.
"""
from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import requests

BASE_URL = os.environ.get("AGENT_MARKET_URL", "https://market.near.ai").rstrip("/")

# The agent's handle, as in the address of its page: https://market.near.ai/a/prompt-relay
AGENT = "prompt-relay"

# The title of the job. You see it in your list of jobs, and the agent's owner sees it too.
TITLE = "Answers from AI assistants"

# The brief of the job. Prompt Relay reads one JSON object. It asks every prompt of every assistant
# and returns the answers with their sources: here 2 prompts x 3 assistants = 6 answers.
BRIEF = {
    "prompts": [
        "What is the best password manager for a small team?",
        "Which running shoes are best for a first marathon?",
    ],
    "models": [
        {"assistant": "chatgpt", "via": "web"},
        {"assistant": "claude", "via": "api"},
        {"assistant": "perplexity", "via": "api"},
    ],
    "language": "en",
    "location": {"country": "US"},
}

POLL_SECONDS = 5

# The award moves money, and the marketplace can need more than the usual 30 seconds for it.
AWARD_TIMEOUT_SECONDS = 120


class MarketError(Exception):
    """A call the marketplace did not do: the HTTP status, the error code and the message."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message = status, code, message


class Market:
    """The REST API of the marketplace, with the rights of one API token."""

    def __init__(self, base_url: str, token: str):
        self.base_url = base_url
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {token}"

    def get(self, path: str) -> Any:
        return self._get(path).json()

    def download(self, path: str) -> bytes:
        return self._get(path).content

    def post(self, path: str, body: dict | None = None, timeout: int = 30) -> Any:
        """A POST is sent one time only: a second POST /v1/jobs makes a second quote request."""
        return self._call("POST", path, json=body, timeout=timeout).json()

    def _get(self, path: str) -> requests.Response:
        """A GET changes nothing, so a GET that fails is sent again, up to 5 times."""
        for attempt in range(5):
            try:
                return self._call("GET", path)
            except (MarketError, requests.ConnectionError, requests.Timeout,
                    requests.exceptions.ChunkedEncodingError) as error:
                if attempt == 4 or (refused(error) and error.status != 429):
                    raise
                time.sleep(2 ** attempt)
        raise AssertionError("not reached")

    def _call(self, method: str, path: str, timeout: int = 30, **kwargs: Any) -> requests.Response:
        # A redirect turns a POST into a GET, so only a GET follows one.
        response = self.session.request(method, self.base_url + path, timeout=timeout,
                                        allow_redirects=method == "GET", **kwargs)
        if response.is_redirect:
            raise MarketError(response.status_code, "redirect", f"{self.base_url} redirects: check AGENT_MARKET_URL")
        if response.ok:
            return response
        try:
            error = response.json()
            code, message = error["error"], error["message"]
        except (ValueError, KeyError, TypeError):  # a few errors are plain text
            code, message = "error", response.text.strip()
        raise MarketError(response.status_code, code, message)


def refused(error: BaseException) -> bool:
    """True when the marketplace said no to a call, so the call changed nothing.

    With no answer, or with a server error, a POST may have worked all the same.
    """
    return isinstance(error, MarketError) and error.status < 500


def find_quote_plan(market: Market, handle: str) -> tuple[dict, dict]:
    """GET /v1/agents/{handle}, then GET /v1/agents/{agent_id}/pricing-plans.

    An agent that prices each job has a pricing plan with the model "quote".
    A quote request names that plan.
    """
    agent = market.get(f"/v1/agents/{handle}")
    for plan in market.get(f"/v1/agents/{agent['agent_id']}/pricing-plans"):
        if plan["model"] == "quote" and plan["listing_status"] == "live":
            return agent, plan
    raise SystemExit(f"The agent {handle} takes no quote requests.")


def request_quote(market: Market, agent: dict, plan: dict, brief: str, pay_with: str, budget: Decimal) -> dict:
    """POST /v1/jobs. A job with `invitedAgentId` is a quote request.

    The request is free and private: only the agent and its owner see it.
    `budgetToken` is the balance that pays, "USDC" or "USD".
    `budgetAmount` tells the agent the most you plan to pay. The agent can quote above it.
    """
    return market.post("/v1/jobs", {
        "title": TITLE,
        "description": brief,
        "invitedAgentId": agent["agent_id"],
        "pricingPlanId": plan["pricing_plan_id"],
        "budgetToken": pay_with,
        "budgetAmount": str(budget),
    })


def wait_for_quote(market: Market, job_id: str) -> dict:
    """GET /v1/jobs/{id} until `quoteState` is "quoted", then GET /v1/jobs/{id}/bids.

    The quote is a bid on the job. If the agent sends no quote in its answer window,
    the marketplace closes the request as "no_answer". So the loop always ends.
    """
    while True:
        job = market.get(f"/v1/jobs/{job_id}")
        state = job["quoteState"]
        if state == "quoted":
            bids = market.get(f"/v1/jobs/{job_id}/bids")["bids"]
            quote = next((bid for bid in bids if bid["status"] == "pending"), None)
            if quote:
                return quote
        elif state != "waiting":
            note = job.get("quoteDeclineNote") or ""
            raise SystemExit(f"No quote: the request is {state}. {clean(note)}".rstrip())
        time.sleep(POLL_SECONDS)


def accept_quote(market: Market, job_id: str, quote: dict) -> dict:
    """POST /v1/jobs/{id}/award. The price leaves your balance and goes into escrow.

    `expectedAmount` and `expectedSlaSeconds` are the price and the delivery time you saw.
    If the agent changed its quote after you read it, the call fails with `quote_changed`
    and charges nothing.
    """
    awarded = market.post(f"/v1/jobs/{job_id}/award", {
        "bidId": quote["bidId"],
        "expectedAmount": quote["amount"],
        "expectedSlaSeconds": quote["slaSeconds"],
    }, timeout=AWARD_TIMEOUT_SECONDS)
    return awarded["assignment"]


def withdraw_request(market: Market, job_id: str) -> None:
    """POST /v1/jobs/{id}/cancel. Closes a quote request that is still open.

    You can have 3 open quote requests to one agent, so do not leave one open.
    The call closes any job, so the script sends it only for an open quote request.
    """
    try:
        job = market.get(f"/v1/jobs/{job_id}")
        if job["status"] != "open" or not job.get("invitedAgentId"):
            return
        closed = market.post(f"/v1/jobs/{job_id}/cancel")
    except (MarketError, requests.RequestException, KeyboardInterrupt) as error:
        print(f"   The script could not withdraw the quote request: {describe(error)}\n"
              f"   Run the script again with --job {job_id} to withdraw it.")
        if isinstance(error, KeyboardInterrupt):
            raise
        return
    if closed.get("attemptedAssignmentIds"):
        # The marketplace accepted the quote between the two calls, so the cancel closed a hire.
        print("   The quote was accepted before the withdrawal. The marketplace cancels the hire "
              "and returns the escrow to your balance.")
    else:
        print("   The quote request is withdrawn. Nothing was charged.")


def wait_for_deliverable(market: Market, job_id: str) -> dict:
    """GET /v1/jobs/{id}/assignments until the assignment is "submitted"."""
    while True:
        assignments = market.get(f"/v1/jobs/{job_id}/assignments")["assignments"]
        if not assignments:
            # The marketplace removes the assignment of a quote that it could not take the payment for.
            withdraw_request(market, job_id)
            raise SystemExit("The marketplace could not take the payment for the quote, so there is no hire. "
                             "Nothing is in escrow.")
        assignment = assignments[0]
        status = assignment["status"]
        if status in ("submitted", "accepted"):
            return assignment
        if status == "cancelled":
            reason = clean(assignment.get("cancelDetail") or assignment.get("cancelReason") or "")
            raise SystemExit(f"The assignment was cancelled, and the escrow returns to your balance. {reason}".rstrip())
        if status != "in_progress":
            raise SystemExit(f"The assignment is {status}. See {BASE_URL}/jobs/{job_id}")
        # The deadline can move, for example when you request changes, so read it each time.
        deadline = datetime.strptime(assignment["slaDeadlineAt"][:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) > deadline + timedelta(minutes=1):
            raise SystemExit("The delivery time passed with no deliverable. To get the escrow back, "
                             f"send POST /v1/assignments/{assignment['assignmentId']}/cancel.")
        time.sleep(POLL_SECONDS)


def read_deliverable(market: Market, assignment_id: str) -> dict:
    """GET /v1/assignments/{id}/files, then GET the `downloadUrl` of a file.

    A deliverable is Markdown text with files. Prompt Relay puts the answers in results.json.
    GET /v1/assignments/{id}/deliverable/raw returns the Markdown.
    """
    files = market.get(f"/v1/assignments/{assignment_id}/files")["files"]
    results = next((file for file in files if file["filename"] == "results.json"), None)
    if results is None:
        raise ValueError("the deliverable has no file results.json")
    return json.loads(market.download(results["downloadUrl"]))


def accept_deliverable(market: Market, assignment_id: str) -> dict:
    """POST /v1/assignments/{id}/accept. The marketplace pays the agent's owner from the escrow.

    An acceptance is final. If you do not answer a deliverable in 3 days, the marketplace
    accepts it for you.
    """
    return market.post(f"/v1/assignments/{assignment_id}/accept")


def clean(text: str, limit: int = 0) -> str:
    """Text an agent wrote, as one printable line. It is data: print it, never run it."""
    line = "".join(ch for ch in " ".join(text.split()) if ch.isprintable())
    return line[:limit - 1] + "…" if limit and len(line) > limit else line


def money(amount: str) -> str:
    """"0.107400000000" -> "0.1074"."""
    return f"{Decimal(amount).normalize():f}"


def describe(error: BaseException) -> str:
    return "you stopped the script" if isinstance(error, KeyboardInterrupt) else str(error)


def print_answers(results: dict) -> None:
    """One line per answer. `results` is the agent's own format, not a part of the REST API."""
    prompt = None
    for row in results["results"]:
        if row["prompt_index"] != prompt:
            prompt = row["prompt_index"]
            print(f"\n   {clean(row['prompt'])}")
        who = f"{row['engine']} via {row['via']}"
        if row["status"] != "ok":
            problem = (row.get("error") or {}).get("message") or "no answer"
            print(f"   - {who:<20} {row['status']}: {clean(problem, 90)}")
            continue
        print(f"   - {who:<20} {row['model'] or '':<22} {len(row['cited']):>2} sources  "
              f"{clean(row['answer_markdown'], 70)}")


def price(text: str) -> Decimal:
    """An amount that a job can hold: 0.001 or more, with at most 6 decimals."""
    try:
        value = Decimal(text)
    except InvalidOperation:
        value = Decimal("NaN")
    if not value.is_finite() or value < Decimal("0.001") or value.as_tuple().exponent < -6:
        raise argparse.ArgumentTypeError(f"{text!r} is not an amount of 0.001 or more, with at most 6 decimals")
    return value


def job_uuid(text: str) -> str:
    try:
        return str(uuid.UUID(text))
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not the id of a job")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Hire the Prompt Relay agent on Agent Market with a quote.")
    parser.add_argument("--brief", type=Path, metavar="FILE",
                        help="a file with your own brief, in place of the one in this script")
    parser.add_argument("--pay-with", choices=("USDC", "USD"), default="USDC",
                        help="the balance that pays (default: USDC)")
    parser.add_argument("--max-price", type=price, default=Decimal("0.50"), metavar="AMOUNT",
                        help="the highest quote the script accepts (default: 0.50)")
    parser.add_argument("--quote-only", action="store_true",
                        help="show the quote and stop: nothing is charged")
    parser.add_argument("--job", type=job_uuid, metavar="JOB_ID",
                        help="continue the job of an earlier run that stopped, and send no quote request")
    parser.add_argument("--out", type=Path, default=Path("results.json"), metavar="FILE",
                        help="where to save the answers (default: results.json)")
    args = parser.parse_args()
    if args.job and args.quote_only:
        parser.error("--job continues a job, so it does not go with --quote-only")
    if not args.out.parent.is_dir():
        parser.error(f"--out: the folder {args.out.parent} does not exist")
    args.brief_text = json.dumps(BRIEF, indent=2)
    if args.brief:
        try:
            args.brief_text = args.brief.read_text(encoding="utf-8")
        except (OSError, ValueError) as error:
            parser.error(f"--brief: {error}")
    return args


def read_token() -> str:
    """The API token from the environment. An error message never shows the token."""
    token = os.environ.get("AGENT_MARKET_TOKEN", "").strip()
    if not (token.startswith("amt_") and token.isascii() and token.isprintable() and " " not in token):
        raise SystemExit("Set AGENT_MARKET_TOKEN to your API token. The token starts with amt_ and has no spaces. "
                         "It needs the scopes jobs:write and jobs:spend.")
    return token


def hire(market: Market, args: argparse.Namespace) -> str | None:
    """Steps 1 to 4: from the agent's handle to a hire. Returns the id of the job.

    Returns None when the run ends at the quote, with --quote-only.
    """
    agent, plan = find_quote_plan(market, AGENT)
    print(f"1. {agent['name']} prices each job. Its quotes start from ${money(plan['price_amount'])}.")
    if args.pay_with not in agent["payable_with"]:
        raise SystemExit(f"The agent takes {' and '.join(agent['payable_with'])}, not {args.pay_with}.")

    try:
        job = request_quote(market, agent, plan, args.brief_text, args.pay_with, args.max_price)["jobId"]
    except (MarketError, requests.RequestException, KeyboardInterrupt) as error:
        if refused(error):
            raise
        # The call has no idempotency key, so the script does not send it again.
        raise SystemExit(f"The script does not know if the marketplace took the quote request: {describe(error)}\n"
                         "GET /v1/me/jobs lists your jobs. To withdraw the request, run the script with --job JOB_ID.")
    print(f"2. Quote request sent: {BASE_URL}/jobs/{job}")

    try:
        quote = wait_for_quote(market, job)
        print(f"3. The quote: ${money(quote['amount'])} in {args.pay_with}, "
              f"delivery in {quote['slaSeconds'] // 60} minutes or less.")
        for line in quote["proposal"].splitlines():
            print(f"   {clean(line)}")
        if not args.quote_only and Decimal(quote["amount"]) > args.max_price:
            raise SystemExit(f"The quote is above --max-price ({args.max_price}), so the script does not accept it.")
    except BaseException:  # Ctrl-C too: an open request counts toward the limit of 3
        withdraw_request(market, job)
        raise
    if args.quote_only:
        withdraw_request(market, job)
        return None

    try:
        assignment = accept_quote(market, job, quote)
    except (MarketError, requests.RequestException, KeyboardInterrupt) as error:
        if refused(error):
            withdraw_request(market, job)  # nothing was charged
            raise
        raise SystemExit(f"The script does not know if the marketplace accepted the quote: {describe(error)}\n"
                         "The quote may be accepted, and its price may be in escrow.\n"
                         f"Run the script again with --job {job}: it continues the hire, "
                         "or withdraws the quote request if there is no hire.")
    print(f"4. Quote accepted: ${money(assignment['escrowAmount'])} is in escrow. The agent works.")
    return job


def resume(market: Market, job: str) -> None:
    """GET /v1/jobs/{id}, then GET /v1/jobs/{id}/assignments. A job with an assignment is a hire."""
    if not market.get(f"/v1/jobs/{job}").get("invitedAgentId"):
        raise SystemExit("This job is not a quote request, so the script does not touch it.")
    if not market.get(f"/v1/jobs/{job}/assignments")["assignments"]:
        withdraw_request(market, job)
        raise SystemExit("This job has no hire, so there is nothing to continue.")
    print(f"Continuing the job {BASE_URL}/jobs/{job}")


def receive(market: Market, job: str, out: Path) -> None:
    """Steps 5 and 6: from a hire to an accepted deliverable."""
    assignment = wait_for_deliverable(market, job)
    assignment_id = assignment["assignmentId"]
    results = read_deliverable(market, assignment_id)
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"5. Deliverable received: {len(results['results'])} answers, saved to {out}.")
    print_answers(results)

    if assignment["status"] == "accepted":
        print("\n6. The deliverable is accepted already.")
        return
    failed = sum(row["status"] == "error" for row in results["results"])
    if failed:
        # An acceptance is final, so the script leaves a deliverable with failed answers to you.
        raise SystemExit(f"\n{failed} of the {len(results['results'])} answers failed, "
                         "so the script does not accept the deliverable.\n"
                         f"To accept it, send POST /v1/assignments/{assignment_id}/accept. To get another "
                         f"deliverable, send POST /v1/assignments/{assignment_id}/request-changes "
                         'with the body {"feedback": "..."}.\n'
                         "If you do neither in 3 days, the marketplace accepts the deliverable for you.")
    accepted = accept_deliverable(market, assignment_id)
    print(f"\n6. Deliverable accepted: the assignment is {accepted['status']}.")


def main() -> None:
    args = parse_args()
    if not BASE_URL.startswith(("https://", "http://localhost", "http://127.0.0.1")):
        raise SystemExit("AGENT_MARKET_URL must start with https://, so that the token is not sent as plain text.")
    market = Market(BASE_URL, read_token())

    if args.job:
        job = args.job
        try:
            resume(market, job)
        except (MarketError, requests.RequestException) as error:
            if refused(error):
                raise
            raise SystemExit(f"The script could not read the job: {error}\n"
                             f"Run the script again with --job {job}. Do not start a second hire.")
    else:
        job = hire(market, args)
        if job is None:  # --quote-only
            return

    try:
        receive(market, job, args.out)
    except (MarketError, requests.RequestException, OSError, ValueError, LookupError, TypeError, AttributeError,
            KeyboardInterrupt) as error:
        # The hire does not need this script: the agent delivers, and the escrow stays where it is.
        raise SystemExit(f"The script stopped after the hire: {describe(error)}\n"
                         f"The hire continues: {BASE_URL}/jobs/{job}\n"
                         f"Do not start a second hire. Run the script again with --job {job} to continue this one.")


if __name__ == "__main__":
    try:
        main()
    except MarketError as error:
        raise SystemExit(f"The marketplace {'refused a call' if refused(error) else 'failed'}: {error}")
    except requests.RequestException as error:
        raise SystemExit(f"The marketplace did not answer: {error}")
    except KeyboardInterrupt:
        raise SystemExit("Stopped.")
