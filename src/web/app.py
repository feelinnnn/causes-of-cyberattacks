"""FastAPI backend server for the Causes of Cyberattacks MLOps Drift & Online Learning Lab.

Run:
    PYTHONPATH=src uvicorn web.app:app --host 127.0.0.1 --port 8000 --reload
"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from web.simulation_engine import CyberDriftSimulation

STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(
    title="Causes of Cyberattacks — MLOps Drift & Online Learning Lab",
    version="1.0.0",
)

engine = CyberDriftSimulation()

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/state")
def get_state() -> dict:
    return engine.get_state()


@app.post("/api/advance")
def advance_month() -> dict:
    return engine.advance_one_month()


@app.post("/api/advance-trigger")
def advance_to_trigger() -> dict:
    return engine.advance_to_next_trigger()


@app.post("/api/advance-all")
def advance_all() -> dict:
    return engine.advance_all()


@app.post("/api/reset")
def reset_simulation() -> dict:
    return engine.reset()


@app.get("/api/month-data/{month_index}")
def get_month_data(month_index: int) -> dict:
    if month_index < 1 or month_index > engine.current_month:
        raise HTTPException(status_code=404, detail=f"Month {month_index} has not been simulated yet.")
    return engine.get_month_data(month_index)


@app.get("/api/airflow-dag")
def get_airflow_dag() -> dict:
    return engine.airflow_dag_info
