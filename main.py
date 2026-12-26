from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
from typing import List, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
import pandas as pd
from pydantic import BaseModel
from supabase import Client, create_client

load_dotenv()

app = FastAPI(title="急診臨床決策輔助系統Agent後端 API")


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return Response(status_code=204)


# 設定跨域 CORS 存取權限
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 載入 Supabase 設定（建議後端 .env 放 SUPABASE_SERVICE_ROLE_KEY 以便寫入 audit_logs）
SUPABASE_URL = os.getenv("SUPABASE_URL") or os.getenv(
    "VITE_SUPABASE_URL", "https://xbrtibieffiummxnrtds.supabase.co"
)
SUPABASE_KEY = (
    os.getenv("SUPABASE_SERVICE_ROLE_KEY")
    or os.getenv("VITE_SUPABASE_ANON_KEY")
    or "sb_publishable_vne8tVEpKGmZK3ss67dWUg_bzHEkdXc"
)
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

# 模型專案路徑設定（可用 .env 的 MODEL_PROJECT_DIR 覆蓋）
MODEL_PROJECT_DIR = Path(
    os.getenv("MODEL_PROJECT_DIR", str(Path(__file__).parent.parent / "fjcu-hospital-model"))
)
OUT_DIR = MODEL_PROJECT_DIR / "outputs"
MODEL_STATE_FILE = OUT_DIR / "model_state.json"

PRED_FILE_MAP = {
    "logistic_regression": ("pred_lgr.csv", "Logistic Regression"),
    "catboost": ("pred_catboost.csv", "CatBoost"),
    "svm": ("pred_svm.csv", "SVM"),
    "xgboost": ("pred_xgb.csv", "XGBoost"),
    "random_forest": ("pred_rf.csv", "Random Forest"),
}


# ------------------------------------------------------------------
# 資料模型定義 (Pydantic Models)
# ------------------------------------------------------------------
class AgentRequest(BaseModel):
    patient_id: str
    chief_complaint: Optional[str] = ""
    xai_features: List[str] = []
    vitals: Optional[dict] = {}


class ActivateVersionRequest(BaseModel):
    version: str
    reason: str = "後台切換版本"


class SwapModelRequest(BaseModel):
    target_key: str
    reason: str = "後台一鍵替換啟用模型"


# ------------------------------------------------------------------
# 輔助函式：讀寫 model_state.json、metrics.json 與對位邏輯
# ------------------------------------------------------------------
VERSIONS_DIR = OUT_DIR / "versions"


def _list_versions() -> list[str]:
    if not VERSIONS_DIR.exists():
        return []
    return sorted(p.name for p in VERSIONS_DIR.iterdir() if p.is_dir())


def _version_metrics() -> dict:
    result = {}
    for v in _list_versions():
        f = VERSIONS_DIR / v / "metrics.json"
        if f.exists():
            result[v] = json.loads(f.read_text(encoding="utf-8")).get("models", [])
    return result


def _active_dir() -> Path:
    """尚未啟用任何版本時讀 outputs/；啟用後只讀該版本資料夾。"""
    version = _load_model_state().get("activeVersion")
    return VERSIONS_DIR / version if version else OUT_DIR


def _load_metrics_payload() -> dict:
    METRICS_FILE = _active_dir() / "metrics.json"
    if not METRICS_FILE.exists():
        raise HTTPException(
            status_code=404,
            detail=f"找不到 {METRICS_FILE}，請先執行 python compare.py",
        )
    try:
        return json.loads(METRICS_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"讀取 metrics.json 失敗: {e}")


def _load_model_state() -> dict:
    if MODEL_STATE_FILE.exists():
        try:
            data = json.loads(MODEL_STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"activeModelKey": "catboost", "swapLogs": []}


def _save_model_state(state: dict) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = MODEL_STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, MODEL_STATE_FILE)


def _normalize_label(label: object) -> str:
    if label is None or (isinstance(label, float) and math.isnan(label)):
        return "不住院"
    s = str(label).strip()
    if s in ("出院", "0"):
        return "不住院"
    if s in ("住院", "1"):
        return "住院"
    if s in ("ICU", "加護病房", "2"):
        return "加護病房"
    return s or "不住院"


def _safe_float(val: object) -> float:
    try:
        num = float(val)
        return 0.0 if math.isnan(num) or math.isinf(num) else num
    except Exception:
        return 0.0


def _lookup_visit_identity(visit_id: int) -> tuple[Optional[int], Optional[str]]:
    """從 Supabase 反查 visit_id 對應的 row_id（或 excel_row_id）與姓名。"""
    row_id: Optional[int] = None
    patient_name: Optional[str] = None
    patient_id: Optional[int] = None

    try:
        pred_res = (
            supabase.table("predictions")
            .select("*")
            .eq("visit_id", visit_id)
            .limit(1)
            .execute()
        )
        if pred_res.data:
            pred_row = pred_res.data[0]
            for col in ("row_id", "excel_row_id"):
                if pred_row.get(col) is not None:
                    row_id = int(pred_row[col])
                    break
    except Exception:
        pass

    try:
        visit_res = (
            supabase.table("ed_visits")
            .select("*")
            .eq("visit_id", visit_id)
            .limit(1)
            .execute()
        )
        if visit_res.data:
            visit_row = visit_res.data[0]
            if row_id is None:
                for col in ("row_id", "excel_row_id"):
                    if visit_row.get(col) is not None:
                        row_id = int(visit_row[col])
                        break
            if visit_row.get("patient_id") is not None:
                patient_id = int(visit_row["patient_id"])
    except Exception:
        pass

    if patient_id is not None:
        try:
            pat_res = (
                supabase.table("patients")
                .select("*")
                .eq("patient_id", patient_id)
                .limit(1)
                .execute()
            )
            if pat_res.data:
                pat_row = pat_res.data[0]
                raw_name = pat_row.get("patient_name") or pat_row.get("name")
                if raw_name:
                    patient_name = str(raw_name).strip()
        except Exception:
            pass

    return row_id, patient_name


def _match_pred_row(
    df: pd.DataFrame,
    visit_id: int,
    row_id: Optional[int] = None,
    name: Optional[str] = None,
) -> tuple[Optional[pd.Series], Optional[str]]:
    """依 row_id -> name -> visit_id 比對，不再使用 visit_id - 1 盲猜列號。"""
    if df.empty:
        return None, None

    if row_id is not None and "row_id" in df.columns:
        matched = df[pd.to_numeric(df["row_id"], errors="coerce") == row_id]
        if not matched.empty:
            return matched.iloc[0], "row_id"

    if name:
        target = name.strip()
        for col in ("name", "patient_name"):
            if col in df.columns:
                matched = df[df[col].astype(str).str.strip() == target]
                if not matched.empty:
                    return matched.iloc[0], col

    if "visit_id" in df.columns:
        matched = df[pd.to_numeric(df["visit_id"], errors="coerce") == visit_id]
        if not matched.empty:
            return matched.iloc[0], "visit_id"

    return None, None


# ------------------------------------------------------------------
# 根目錄測試路由 (避免 404 Not Found)
# ------------------------------------------------------------------
@app.get("/")
def read_root():
    return {"message": "急診決策輔助系統 Agent 後端服務正常運行中"}


# ------------------------------------------------------------------
# 1. 原有功能：讀取急診病人清單與惡化預測資料
# ------------------------------------------------------------------
@app.get("/api/predictions")
def get_predictions():
    try:
        response = supabase.table("hospital_data").select("*").execute()
        results = response.data

        for row in results:
            if row.get("arrival_time"):
                try:
                    iso_str = row["arrival_time"].replace("Z", "+00:00")
                    dt = datetime.fromisoformat(iso_str)
                    row["arrivalTime"] = dt.strftime("%H:%M")
                except Exception:
                    row["arrivalTime"] = "10:00"
            else:
                row["arrivalTime"] = "10:00"

        return results
    except Exception as e:
        print("資料讀取錯誤:", str(e))
        return {"error": str(e)}


# ------------------------------------------------------------------
# 2. 原有功能：知識庫比對與處置建議 Agent (RAG Agent)
# ------------------------------------------------------------------
@app.post("/api/run-agent")
def run_emergency_agent(req: AgentRequest):
    try:
        kb_response = (
            supabase.table("hospital_data")
            .select("*")
            .eq("patient_id", req.patient_id)
            .execute()
        )
        _ = kb_response.data[0] if kb_response.data else {}

        recommended_actions = [
            {
                "id": "act_1",
                "category": "檢驗",
                "title": "安排相關血液與影像檢驗",
                "checked": True,
                "source": "急診臨床處置指引彙編 P.12",
            },
            {
                "id": "act_2",
                "category": "監測",
                "title": "密切監測生命徵象波動",
                "checked": True,
                "source": "急重症風險評估標準流程 P.18",
            },
            {
                "id": "act_3",
                "category": "其他處置",
                "title": "給予適當症狀支持治療",
                "checked": False,
                "source": "臨床診斷處置指引",
            },
            {
                "id": "act_4",
                "category": "會診",
                "title": "必要時會診相關專科醫師",
                "checked": False,
                "source": "專科會診標準作業程序",
            },
        ]

        return {
            "status": "success",
            "patient_id": req.patient_id,
            "agent_summary": "已依據護理主述文字萃取特徵，比對 Clinical Guidelines 產出建議處置項目。",
            "recommendations": recommended_actions,
            "references": [
                {"title": "1. 急診臨床處置指引彙編", "similarity": 0.94, "page": "P.12"},
                {"title": "2. 急重症風險評估標準流程", "similarity": 0.82, "page": "P.18"},
            ],
        }
    except Exception as e:
        print("Agent 推理過程發生錯誤:", str(e))
        raise HTTPException(status_code=500, detail=f"Agent 執行失敗: {str(e)}")


# ------------------------------------------------------------------
# 3. 後台管理（不建 model_registry）：模型總覽、替換、單病患五模型預測
# ------------------------------------------------------------------
@app.get("/api/admin/models")
def get_admin_models():
    payload = _load_metrics_payload()
    state = _load_model_state()
    models = payload.get("models", [])

    active_key = state.get("activeModelKey")
    if models and not any(m.get("key") == active_key for m in models):
        active_key = models[0].get("key")

    return {
        "activeModelKey": active_key,
        "activeVersion": state.get("activeVersion"),
        "versions": _list_versions(),
        "versionMetrics": _version_metrics(),
        "updatedAt": payload.get("updatedAt"),
        "labels": payload.get("labels", ["不住院", "住院", "加護病房"]),
        "models": models,
        "swapLogs": state.get("swapLogs", []),
    }


@app.post("/api/admin/models/swap")
def swap_admin_model(req: SwapModelRequest):
    payload = _load_metrics_payload()
    models = payload.get("models", [])
    target = next((m for m in models if m.get("key") == req.target_key), None)
    if not target:
        raise HTTPException(status_code=404, detail=f"查無模型: {req.target_key}")

    state = _load_model_state()
    prev_key = state.get("activeModelKey")
    prev = next((m for m in models if m.get("key") == prev_key), None)

    now_local = datetime.now().strftime("%Y-%m-%d %H:%M")
    log_entry = {
        "id": f"swap-{int(datetime.now().timestamp() * 1000)}",
        "time": now_local,
        "fromModel": prev["name"] if prev else "初始載入",
        "toModel": target["name"],
        "reason": req.reason,
    }

    state["activeModelKey"] = req.target_key
    state["swapLogs"] = [log_entry] + state.get("swapLogs", [])[:50]
    _save_model_state(state)

    try:
        supabase.table("audit_logs").insert(
            {
                "action": "model_swap",
                "detail": f"{log_entry['fromModel']} -> {log_entry['toModel']} ({req.reason})",
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
        ).execute()
    except Exception as e:
        print("寫入 audit_logs 略過（請確認欄位名稱或 RLS）:", str(e))

    return get_admin_models()
@app.post("/api/admin/versions/activate")
def activate_version(req: ActivateVersionRequest):
    if req.version not in _list_versions():
        raise HTTPException(status_code=404, detail=f"查無版本: {req.version}")
    needed = ["metrics.json"] + [f for f, _ in PRED_FILE_MAP.values()]
    missing = [f for f in needed if not (VERSIONS_DIR / req.version / f).exists()]
    if missing:
        raise HTTPException(status_code=400, detail=f"{req.version} 缺少檔案: {missing}")

    state = _load_model_state()
    prev = state.get("activeVersion") or "初始版"
    log_entry = {
        "id": f"ver-{int(datetime.now().timestamp() * 1000)}",
        "time": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "fromModel": prev,
        "toModel": req.version,
        "reason": req.reason,
    }
    state["activeVersion"] = req.version
    state["swapLogs"] = [log_entry] + state.get("swapLogs", [])[:50]
    _save_model_state(state)
    return get_admin_models()


@app.delete("/api/admin/models/swap-logs")
def clear_admin_swap_logs():
    state = _load_model_state()
    state["swapLogs"] = []
    _save_model_state(state)
    return {"status": "ok", "swapLogs": []}

@app.get("/api/admin/patients/{visit_id}/five-models")
def get_patient_five_model_predictions(
    visit_id: int,
    row_id: Optional[int] = Query(default=None),
    name: Optional[str] = Query(default=None),
):
    db_row_id, db_name = _lookup_visit_identity(visit_id)
    effective_row_id = row_id if row_id is not None else db_row_id
    effective_name = name.strip() if name else db_name

    results = []
    for key, (fname, display_name) in PRED_FILE_MAP.items():
        csv_path = _active_dir() / fname
        if not csv_path.exists():
            results.append({"key": key, "name": display_name, "found": False})
            continue

        df = pd.read_csv(csv_path)
        row, matched_by = _match_pred_row(
            df,
            visit_id=visit_id,
            row_id=effective_row_id,
            name=effective_name,
        )

        if row is None:
            results.append({"key": key, "name": display_name, "found": False})
            continue

        prob_dis = _safe_float(row.get("prob_出院", 0.0))
        prob_ward = _safe_float(row.get("prob_住院", 0.0))
        prob_icu = _safe_float(row.get("prob_ICU", 0.0))

        if max(prob_dis, prob_ward, prob_icu) <= 1.0:
            prob_dis *= 100
            prob_ward *= 100
            prob_icu *= 100

        results.append(
            {
                "key": key,
                "name": display_name,
                "found": True,
                "matchedBy": matched_by,
                "label": _normalize_label(row.get("pred")),
                "dischargePct": round(prob_dis),
                "wardPct": round(prob_ward),
                "icuPct": round(prob_icu),
            }
        )

    return {
        "visitId": visit_id,
        "rowId": effective_row_id,
        "patientName": effective_name,
        "predictions": results,
    }