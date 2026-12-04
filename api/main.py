# OVERVIEW
# The pollbox API.
# Endpoints so far:
#   GET /health  -> "ok" if the process is alive (never touches the database)
#   GET /ready   -> "ready" if the database answers, else HTTP 503
# At startup the API runs schema.sql so the tables exist.
# The database location comes from environment variables, nothing is hardcoded.

# Standard library: read environment variables.
import os
# Standard library: build the path to schema.sql next to this file.
from pathlib import Path
# Standard library: helper to run code at startup (and shutdown).
from contextlib import asynccontextmanager

# The PostgreSQL driver.
import psycopg2
# Redis client, used for the vote queue.
import redis
# Standard library: turn a dictionary into JSON text.
import json
# FastAPI: the app class, and an exception that turns into an HTTP error.
from fastapi import FastAPI, HTTPException
from fastapi import Query                       # add next to the other fastapi import

# Pydantic: describes and validates the JSON bodies the API accepts.
from pydantic import BaseModel

# Standard library: a precise clock to time each request.
import time
# FastAPI: the request object (for the middleware) and a plain response (for /metrics).
from fastapi import Request, Response
# Prometheus client: metric types, plus the text serialiser and its content type.
from prometheus_client import Counter, Histogram, generate_latest, CONTENT_TYPE_LATEST


# Open a new connection to Postgres using the environment variables.
def get_conn():
    # Return the connection object.
    return psycopg2.connect(
        # Host name of the database (the service name in compose, a Service in Kubernetes).
        host=os.environ["DB_HOST"],
        # Database name.
        dbname=os.environ["POSTGRES_DB"],
        # Database user.
        user=os.environ["POSTGRES_USER"],
        # Database password.
        password=os.environ["POSTGRES_PASSWORD"],
    )


# Create the tables if they don't exist yet.
def init_db():
    # Read the SQL text of schema.sql, which sits in the same folder as this file.
    schema = (Path(__file__).parent / "schema.sql").read_text()
    # Open a connection.
    conn = get_conn()
    # Always close it at the end, even if something fails.
    try:
        # "with conn" commits the transaction if no error occurred.
        with conn:
            # A cursor sends SQL to the database.
            with conn.cursor() as cur:
                # Run the whole schema (safe to repeat, thanks to IF NOT EXISTS).
                cur.execute(schema)
    finally:
        # Release the connection.
        conn.close()


# Code that runs once when the API starts (before the "yield") and when it stops.
@asynccontextmanager
async def lifespan(app):
    # Make sure the tables exist before serving requests.
    init_db()
    # The API serves requests while execution is paused here.
    yield


# Create the application and attach the startup code.
app = FastAPI(lifespan=lifespan)

# ---- METRICS ----------------------------------------------------------------
# OVERVIEW: every HTTP request is counted and timed by a middleware, labelled by
# method, ROUTE TEMPLATE (not the raw URL) and status. /metrics exposes it all.

# Counter: total requests; it only goes up. 3 labels = 3 dimensions of the series.
REQUESTS = Counter("pollbox_http_requests_total", "HTTP requests", ["method", "route", "status"])
# Histogram: how long requests took, in seconds; buckets are the upper bounds of each slice.
LATENCY = Histogram(
    "pollbox_http_request_duration_seconds", "HTTP request duration",
    # 8 buckets from 10 ms to 2.5 s: wide enough for this small API; +Inf is added automatically.
    ["method", "route"], buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5),
)
# Counter: votes accepted (202) and pushed to Redis; compare later with votes stored by the worker.
VOTES_QUEUED = Counter("pollbox_votes_queued_total", "Votes accepted and queued in Redis")


# Run this function around every request.
@app.middleware("http")
async def metrics_middleware(request: Request, call_next):
    # Do not measure the scrapes themselves: they would pollute the numbers.
    if request.url.path == "/metrics":
        return await call_next(request)
    # Start the stopwatch.
    start = time.perf_counter()
    # Assume failure; overwritten if the handler returns normally.
    status = "500"
    try:
        # Let FastAPI run the real handler.
        response = await call_next(request)
        # Remember the real status code as text (labels are strings).
        status = str(response.status_code)
        # Hand the response back to the client.
        return response
    finally:
        # Runs on success AND on a crash, so errors are counted too.
        route = request.scope.get("route")
        # The template, e.g. "/polls/{poll_id}"; unknown URLs share ONE label so scanners cannot create series.
        path = route.path if route else "unmatched"
        # Count the request.
        REQUESTS.labels(request.method, path, status).inc()
        # Record how long it took.
        LATENCY.labels(request.method, path).observe(time.perf_counter() - start)


# The endpoint Prometheus scrapes; hidden from the OpenAPI docs.
@app.get("/metrics", include_in_schema=False)
def metrics():
    # Serialise every registered metric in the text format Prometheus reads.
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
# -----------------------------------------------------------------------------

# Register the function below as the handler for GET /health.
@app.get("/health")
# Liveness: no database call on purpose.
def health():
    # FastAPI turns the dictionary into JSON.
    return {"status": "ok"}


# Register the function below as the handler for GET /ready.
@app.get("/ready")
# Readiness: only OK if the database answers.
def ready():
    # Try to talk to the database.
    try:
        # Open a connection.
        conn = get_conn()
        # Always close it at the end.
        try:
            # A cursor sends SQL to the database.
            with conn.cursor() as cur:
                # The simplest possible query: "are you there?".
                cur.execute("SELECT 1")
        finally:
            # Release the connection.
            conn.close()
    # Any failure (host unknown, wrong password, database down)...
    except Exception:
        # ...becomes HTTP 503 "service unavailable".
        raise HTTPException(status_code=503, detail="database not reachable")
    # Everything worked.
    return {"status": "ready"}



# The JSON body expected by POST /polls.
class PollIn(BaseModel):
    # The question of the poll.
    question: str
    # The list of answers a voter can choose from.
    options: list[str]


# Register the function below as the handler for POST /polls; success answers 201 "created".
@app.post("/polls", status_code=201)
# "poll" is filled by FastAPI from the JSON body, already validated by PollIn.
def create_poll(poll: PollIn):
    # A poll needs a non-empty question and at least two options.
    if not poll.question.strip() or len(poll.options) < 2:
        # Refuse with HTTP 400 "bad request" and a readable message.
        raise HTTPException(status_code=400, detail="a poll needs a question and at least 2 options")
    # Open a connection.
    conn = get_conn()
    # Always close it at the end.
    try:
        # "with conn" commits everything together, or rolls back if an error occurs.
        with conn:
            # A cursor sends SQL to the database.
            with conn.cursor() as cur:
                # Insert the poll; %s is a placeholder, the value is sent separately (no SQL injection).
                cur.execute("INSERT INTO polls (question) VALUES (%s) RETURNING id", (poll.question,))
                # RETURNING gave us the new id; read it from the result.
                poll_id = cur.fetchone()[0]
                # One row per option, each pointing at the new poll.
                for label in poll.options:
                    # Insert one option.
                    cur.execute("INSERT INTO options (poll_id, label) VALUES (%s, %s)", (poll_id, label))
    finally:
        # Release the connection.
        conn.close()
    # Answer with what was created.
    return {"id": poll_id, "question": poll.question, "options": poll.options}


@app.get("/polls")
def list_polls(limit: int = Query(10, ge=1, le=100), offset: int = Query(0, ge=0)):
    # limit: how many polls (1 to 100, default 10). offset: how many to skip (default 0).
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, question FROM polls ORDER BY id DESC LIMIT %s OFFSET %s", (limit, offset))
            rows = cur.fetchall()
    finally:
        conn.close()
    return [{"id": r[0], "question": r[1]} for r in rows]



    
# Register the function below as the handler for GET /polls/{poll_id}.
@app.get("/polls/{poll_id}")
# poll_id comes from the URL; FastAPI converts it to an integer (HTTP 422 if it isn't one).
def get_poll(poll_id: int):
    # Open a connection.
    conn = get_conn()
    # Always close it at the end.
    try:
        # A cursor sends SQL to the database.
        with conn.cursor() as cur:
            # One row per option: its label and how many votes point at it.
            cur.execute(
                # LEFT JOIN keeps options that have no votes yet (their count is 0).
                "SELECT p.question, o.id, o.label, COUNT(v.id) "
                "FROM polls p "
                "JOIN options o ON o.poll_id = p.id "
                "LEFT JOIN votes v ON v.option_id = o.id "
                "WHERE p.id = %s "
                "GROUP BY p.question, o.id, o.label "
                "ORDER BY o.id",
                # The value of %s, passed separately from the SQL text.
                (poll_id,),
            )
            # Fetch all the result rows.
            rows = cur.fetchall()
    # Release the connection.
    finally:
        conn.close()
    # No rows means the poll doesn't exist (or has no options).
    if not rows:
        # Answer HTTP 404 "not found".
        raise HTTPException(status_code=404, detail="poll not found")
    # Build the answer: the question (same on every row) and the list of options with counts.
    return {
        # The poll id from the URL.
        "id": poll_id,
        # The question, taken from the first row.
        "question": rows[0][0],
        # One dictionary per option.
        "options": [{"id": r[1], "label": r[2], "votes": r[3]} for r in rows],
    }


# Open a connection to Redis (a lightweight client object, created per call).
def get_redis():
    # REDIS_HOST is the host name of Redis; 6379 is Redis's default port.
    return redis.Redis(host=os.environ["REDIS_HOST"], port=6379)


# Describes the JSON that POST /polls/{id}/vote must receive.
class VoteIn(BaseModel):
    # The id of the option the voter chose.
    option_id: int


# Register the function below as the handler for POST /polls/{poll_id}/vote; 202 = "accepted".
@app.post("/polls/{poll_id}/vote", status_code=202)
# poll_id comes from the URL, "body" is the validated JSON.
def vote(poll_id: int, body: VoteIn):
    # Open a database connection.
    conn = get_conn()
    # Always close it at the end.
    try:
        # A cursor sends SQL to the database.
        with conn.cursor() as cur:
            # Does this option exist AND belong to this poll?
            cur.execute(
                "SELECT 1 FROM options WHERE id = %s AND poll_id = %s",
                # The values of the two %s placeholders, in order.
                (body.option_id, poll_id),
            )
            # One row if it exists, None otherwise.
            found = cur.fetchone()
    # Release the connection.
    finally:
        conn.close()
    # Reject a vote for an unknown option before it enters the queue.
    if not found:
        # HTTP 404 "not found".
        raise HTTPException(status_code=404, detail="option not found in this poll")
    # Put the vote at the left end of the Redis list "votes" (the worker will read it from the other end).
    get_redis().lpush("votes", json.dumps({"option_id": body.option_id}))
        # One more vote accepted and queued.
    VOTES_QUEUED.inc()
    # Answer right away: the vote is accepted, not yet counted.
    return {"status": "accepted"}
