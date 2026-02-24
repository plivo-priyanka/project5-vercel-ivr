import os
import json
from datetime import datetime

import redis
import psycopg2
from plivo import plivoxml
from flask import Flask, request, jsonify

app = Flask(__name__)


def get_db():
    """Get PostgreSQL connection."""
    return psycopg2.connect(os.getenv("POSTGRES_URL"))


def get_redis():
    """Get Redis connection."""
    return redis.from_url(os.getenv("KV_REDIS_URL"))


def init_db():
    """Create tables if they don't exist."""
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS call_logs (
            id SERIAL PRIMARY KEY,
            caller_number VARCHAR(20),
            called_number VARCHAR(20),
            call_status VARCHAR(50) DEFAULT 'started',
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)
    conn.commit()
    cur.close()
    conn.close()


# --- Health Check ---

@app.route("/api/health", methods=["GET"])
def health():
    status = {"status": "healthy", "redis": "ok", "postgres": "ok", "timestamp": datetime.utcnow().isoformat()}
    try:
        r = get_redis()
        r.ping()
    except Exception as e:
        status["redis"] = "error"
        status["status"] = "unhealthy"
        status["error"] = str(e)
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT 1")
        cur.close()
        conn.close()
    except Exception as e:
        status["postgres"] = "error"
        status["status"] = "unhealthy"
        status["error"] = str(e)
    return jsonify(status)


# --- Database Setup ---

@app.route("/api/setup-db", methods=["GET"])
def setup_db():
    try:
        init_db()
        # Clean up old data with leading spaces
        conn = get_db()
        cur = conn.cursor()
        cur.execute("UPDATE call_logs SET caller_number = TRIM(caller_number), called_number = TRIM(called_number)")
        conn.commit()
        cur.close()
        conn.close()
        return jsonify({"message": "Table created successfully"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# --- Call Log Routes ---

@app.route("/api/log-call", methods=["POST"])
def log_call():
    data = request.form.to_dict() or request.get_json(silent=True) or {}
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO call_logs (caller_number, called_number, call_status) VALUES (%s, %s, %s) RETURNING id",
        (data.get("caller_number", "unknown"), data.get("called_number", "unknown"), data.get("call_status", "started"))
    )
    call_id = cur.fetchone()[0]
    conn.commit()
    cur.close()
    conn.close()
    return jsonify({"message": "Call logged", "id": call_id})


@app.route("/api/call-logs", methods=["GET"])
def call_logs():
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id, caller_number, called_number, call_status, created_at FROM call_logs ORDER BY created_at DESC")
    rows = cur.fetchall()
    cur.close()
    conn.close()
    return jsonify([{
        "id": r[0], "caller_number": r[1], "called_number": r[2],
        "call_status": r[3], "created_at": r[4].isoformat()
    } for r in rows])


@app.route("/api/call-history/<phone_number>", methods=["GET"])
def call_history(phone_number):
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT id, caller_number, called_number, call_status, created_at FROM call_logs WHERE TRIM(caller_number) = %s ORDER BY created_at DESC",
        (phone_number,)
    )
    rows = cur.fetchall()
    cur.close()
    conn.close()
    return jsonify([{
        "id": r[0], "caller_number": r[1], "called_number": r[2],
        "call_status": r[3], "created_at": r[4].isoformat()
    } for r in rows])


# --- Session Routes (Redis) ---

@app.route("/api/start-session", methods=["POST", "GET"])
def start_session():
    caller_id = request.args.get("caller_id", "unknown")
    r = get_redis()
    session_data = json.dumps({"step": "greeting", "started_at": datetime.utcnow().isoformat()})
    r.setex(f"session:{caller_id}", 1800, session_data)
    return jsonify({"message": "Session started", "caller_id": caller_id})


@app.route("/api/get-session", methods=["GET"])
def get_session():
    caller_id = request.args.get("caller_id", "unknown")
    r = get_redis()
    data = r.get(f"session:{caller_id}")
    if not data:
        return jsonify({"error": "No session found"}), 404
    return jsonify({"caller_id": caller_id, "session": json.loads(data), "ttl": r.ttl(f"session:{caller_id}")})


@app.route("/api/update-session", methods=["POST", "GET"])
def update_session():
    caller_id = request.args.get("caller_id", "unknown")
    step = request.args.get("step", "unknown")
    r = get_redis()
    data = r.get(f"session:{caller_id}")
    if not data:
        return jsonify({"error": "No session found"}), 404
    session = json.loads(data)
    session["step"] = step
    ttl = r.ttl(f"session:{caller_id}")
    r.setex(f"session:{caller_id}", ttl if ttl > 0 else 1800, json.dumps(session))
    return jsonify({"message": "Session updated", "session": session})


# --- Plivo IVR Routes ---

@app.route("/api/answer", methods=["GET", "POST"])
def answer_call():
    caller = request.form.get("From", "unknown").strip()
    called = request.form.get("To", "unknown").strip()
    base_url = request.url_root.rstrip("/")

    # Store session in Redis
    try:
        r = get_redis()
        session_data = json.dumps({"step": "main_menu", "caller": caller, "started_at": datetime.utcnow().isoformat()})
        r.setex(f"session:{caller}", 1800, session_data)
    except Exception:
        pass

    # Log call in PostgreSQL
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("INSERT INTO call_logs (caller_number, called_number, call_status) VALUES (%s, %s, %s)", (caller, called, "started"))
        conn.commit()
        cur.close()
        conn.close()
    except Exception:
        pass

    # Step 1: Wait for call to fully connect, then redirect to menu
    response = plivoxml.ResponseElement()
    response.add(plivoxml.WaitElement(length=5))
    response.add(plivoxml.SpeakElement("Welcome to Acme Corp."))
    response.add(plivoxml.RedirectElement(f"{base_url}/api/menu"))

    return str(response.to_string()), 200, {"Content-Type": "application/xml"}


@app.route("/api/menu", methods=["GET", "POST"])
def menu():
    base_url = request.url_root.rstrip("/")

    response = plivoxml.ResponseElement()
    get_digits = plivoxml.GetDigitsElement(
        action=f"{base_url}/api/handle-input",
        method="POST",
        timeout=10,
        num_digits=1,
        retries=1,
    )
    get_digits.add(plivoxml.SpeakElement(
        "Press 1 for Sales. Press 2 for Support. Press 3 to hear your caller I D."
    ))
    response.add(get_digits)
    response.add(plivoxml.SpeakElement("We didn't receive any input. Goodbye."))

    return str(response.to_string()), 200, {"Content-Type": "application/xml"}


@app.route("/api/handle-input", methods=["GET", "POST"])
def handle_input():
    digit = request.form.get("Digits", "").strip()
    caller = request.form.get("From", "unknown").strip()
    base_url = request.url_root.rstrip("/")

    response = plivoxml.ResponseElement()

    # Update Redis session
    try:
        r = get_redis()
        session_raw = r.get(f"session:{caller}")
        if session_raw:
            session = json.loads(session_raw)
            session["step"] = f"pressed_{digit}"
            r.setex(f"session:{caller}", 1800, json.dumps(session))
    except Exception:
        pass

    if digit == "1":
        response.add(plivoxml.SpeakElement("Connecting to sales. Goodbye."))
        _update_call_status(caller, "routed_sales")
    elif digit == "2":
        response.add(plivoxml.SpeakElement("Connecting to support. Goodbye."))
        _update_call_status(caller, "routed_support")
    elif digit == "3":
        spoken_number = " ".join(caller)
        response.add(plivoxml.SpeakElement(f"Your caller I D is {spoken_number}"))
        _update_call_status(caller, "caller_id_requested")
    else:
        response.add(plivoxml.SpeakElement("Invalid option."))
        response.add(plivoxml.RedirectElement(f"{base_url}/api/answer"))
        _update_call_status(caller, "invalid_input")

    return str(response.to_string()), 200, {"Content-Type": "application/xml"}


def _update_call_status(caller, status):
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            "UPDATE call_logs SET call_status = %s WHERE id = (SELECT id FROM call_logs WHERE TRIM(caller_number) = %s ORDER BY created_at DESC LIMIT 1)",
            (status, caller)
        )
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        app.logger.error(f"Failed to update call status: {e}")
