import json
import os
import re
import numpy as np
import httpx
from contextlib import asynccontextmanager
from typing import List, Literal, Dict, Any
from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel
import bm25s
from asyncache import cached
from cachetools import TTLCache

# ---------------------------------------------------------
# CONFIGURATION & GLOBAL VARIABLES
# ---------------------------------------------------------
DATA_PATH = "data/dtu_courses.jsonl" 
CAMPUSAI_API_KEY = os.getenv("CAMPUSAI_API_KEY", "sk-1c1e734d579349d49bb7b1347c05c7d8")
CAMPUSAI_API_URL = "https://chat.campusai.compute.dtu.dk/api/v1/embeddings"
DENSE_MODEL_NAME = "nomic-embed-text"

http_client: httpx.AsyncClient = None

course_data = []      
objective_data = []   

sparse_courses_title = bm25s.BM25()
sparse_courses_prof = bm25s.BM25()
sparse_courses_obj = bm25s.BM25()
sparse_vectorizer_objectives = bm25s.BM25()

dense_embs_courses = None
dense_embs_objectives = None

# ---------------------------------------------------------
# CAMPUS AI EMBEDDING FUNCTIONS
# ---------------------------------------------------------
async def fetch_embeddings_api(texts: List[str], batch_size: int = 100) -> np.ndarray:
    """Fetches embeddings from CampusAI using the global HTTP client."""
    all_embeddings = []
    headers = {
        "Authorization": f"Bearer {CAMPUSAI_API_KEY}",
        "Content-Type": "application/json"
    }
    
    for i in range(0, len(texts), batch_size):
        batch = texts[i:i+batch_size]
        payload = {"model": DENSE_MODEL_NAME, "input": batch}
        
        response = await http_client.post(CAMPUSAI_API_URL, json=payload, headers=headers)
        
        if response.status_code != 200:
            print(f"API Error: {response.text}")
            response.raise_for_status()
            
        data = response.json()
        batch_embs = [item["embedding"] for item in sorted(data["data"], key=lambda x: x["index"])]
        all_embeddings.extend(batch_embs)
            
    return np.array(all_embeddings)

# Cache up to 1000 queries for 1 hour to drop repeat latency to 1ms
@cached(cache=TTLCache(maxsize=1000, ttl=3600))
async def get_cached_query_embedding(query_text: str) -> np.ndarray:
    return await fetch_embeddings_api([query_text])

# ---------------------------------------------------------
# STARTUP / LIFESPAN
# ---------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    global http_client
    global dense_embs_courses, dense_embs_objectives
    global course_data, objective_data

    # Initialize Global HTTP Client
    http_client = httpx.AsyncClient(timeout=60.0)

    print("Loading course data...")
    courses_list = []
    
    if os.path.exists(DATA_PATH):
        with open(DATA_PATH, "r", encoding="utf-8") as f:
            try:
                raw_data = json.load(f)
                if isinstance(raw_data, dict):
                    courses_list = [{"id": k, **v} for k, v in raw_data.items()]
                elif isinstance(raw_data, list):
                    courses_list = raw_data
            except json.JSONDecodeError:
                f.seek(0)
                for line in f:
                    if line.strip():
                        obj = json.loads(line)
                        if "title" not in obj:
                            for k, v in obj.items():
                                courses_list.append({"id": k, **v})
                        else:
                            courses_list.append(obj)
    
    for info in courses_list:
        title = info.get("title", "")
        cid = info.get("course_code", info.get("course_id", info.get("id", "unknown_id")))
        if cid == "unknown_id" and title:
            cid = title.split()[0]
            
        objectives = info.get("learning_objectives", info.get("learning-objectives", []))
        
        fields = info.get("fields", {})
        responsible = fields.get("Responsible", "")
        co_responsible = fields.get("Course co-responsible", "")
        department = fields.get("Department", "")
        
        profs_str = f"{responsible} {co_responsible}"
        objs_str = "\n".join(objectives)
        course_text = f"{title}\n{department}\n{profs_str}\n{objs_str}"
        
        course_data.append({
            "id": cid, 
            "title": title, 
            "profs": profs_str,
            "objs": objs_str,
            "text": course_text 
        })
        
        for obj in objectives:
            objective_data.append({
                "course_id": cid, 
                "title": title, 
                "objective": obj, 
                "text": obj
            })

    print("Initializing BM25 Indices...")
    
    if course_data:
        # 1. BM25 Field Indexing
        sparse_courses_title.index(bm25s.tokenize([c["title"] for c in course_data]))
        sparse_courses_prof.index(bm25s.tokenize([c["profs"] for c in course_data]))
        sparse_courses_obj.index(bm25s.tokenize([c["objs"] for c in course_data]))
        
        course_texts = [c["text"] for c in course_data]
        
        # 2. Dense Embeddings
        if os.path.exists("data/dense_courses.npy"):
            print("Loading Course embeddings from disk cache...")
            dense_embs_courses = np.load("data/dense_courses.npy")
        else:
            print("Fetching Course embeddings from CampusAI...")
            dense_embs_courses = await fetch_embeddings_api(course_texts)
            os.makedirs("data", exist_ok=True)
            np.save("data/dense_courses.npy", dense_embs_courses)

    if objective_data:
        obj_texts = [o["text"] for o in objective_data]
        
        sparse_vectorizer_objectives.index(bm25s.tokenize(obj_texts))
        
        if os.path.exists("data/dense_objectives.npy"):
            print("Loading Objective embeddings from disk cache...")
            dense_embs_objectives = np.load("data/dense_objectives.npy")
        else:
            print("Fetching Objective embeddings from CampusAI...")
            dense_embs_objectives = await fetch_embeddings_api(obj_texts, batch_size=200)
            np.save("data/dense_objectives.npy", dense_embs_objectives)

    print("System ready!")
    yield
    await http_client.aclose()

app = FastAPI(title="DTU Course Information Retrieval API", lifespan=lifespan)

# ---------------------------------------------------------
# ASYNC RETRIEVAL LOGIC
# ---------------------------------------------------------
async def get_search_scores(
    query_text: str, 
    mode: str, 
    alpha: float,
    is_course_level: bool
) -> np.ndarray:
    
    dense_matrix = dense_embs_courses if is_course_level else dense_embs_objectives
    
    if dense_matrix is None:
        return np.array([])
    
    # 1. Sparse Scoring (BM25 with Field Weights)
    sparse_scores = np.zeros(dense_matrix.shape[0])
    if mode in ["sparse", "hybrid"]:
        query_words = re.findall(r'\w+', query_text.lower())
        
        def normalize(scores_array):
            max_val = scores_array.max()
            return scores_array / max_val if max_val > 0 else scores_array

        if is_course_level:
            score_t = normalize(sparse_courses_title.get_scores(query_words))
            score_p = normalize(sparse_courses_prof.get_scores(query_words))
            score_o = normalize(sparse_courses_obj.get_scores(query_words))
            
            # FIELD WEIGHTS: 50% Title, 30% Prof, 20% Objectives
            sparse_scores = (score_t * 0.5) + (score_p * 0.3) + (score_o * 0.2)
        else:
            raw_scores = sparse_vectorizer_objectives.get_scores(query_words)
            sparse_scores = normalize(raw_scores)

    # 2. Dense Scoring (Cached Dot Product)
    dense_scores = np.zeros(dense_matrix.shape[0])
    if mode in ["dense", "hybrid"]:
        query_dense = await get_cached_query_embedding(query_text)
        dense_scores = (query_dense @ dense_matrix.T).flatten()

    # 3. Combine
    if mode == "dense":
        return dense_scores
    elif mode == "sparse":
        return sparse_scores
    else: 
        return (alpha * dense_scores) + ((1 - alpha) * sparse_scores)

# ---------------------------------------------------------
# ASYNC ENDPOINTS
# ---------------------------------------------------------
@app.get("/v1/courses/{course_id}/similar")
async def similar_courses(
    course_id: str,
    top_k: int = Query(10, ge=1, le=50),
    mode: Literal["dense", "sparse", "hybrid"] = "hybrid",
    alpha: float = Query(0.25, ge=0.0, le=1.0)
):
    target_idx = next((i for i, c in enumerate(course_data) if c["id"] == course_id), None)
    if target_idx is None:
        raise HTTPException(status_code=404, detail="Course not found")

    target_text = course_data[target_idx]["text"]
    scores = await get_search_scores(target_text, mode, alpha, is_course_level=True)
    
    top_indices = np.argsort(-scores)[:top_k]
    results = [{"course_id": course_data[i]["id"], "title": course_data[i]["title"], "score": float(scores[i])} for i in top_indices]

    return {"query_course_id": course_id, "results": results, "mode": mode, "top_k": top_k}

@app.get("/v1/search")
async def search_courses(
    query: str,
    top_k: int = Query(10, ge=1, le=50),
    mode: Literal["dense", "sparse", "hybrid"] = "hybrid",
    alpha: float = Query(0.25, ge=0.0, le=1.0)
):
    scores = await get_search_scores(query, mode, alpha, is_course_level=True)
    
    top_indices = np.argsort(-scores)[:top_k]
    results = [{"course_id": course_data[i]["id"], "title": course_data[i]["title"], "score": float(scores[i])} for i in top_indices]

    return {"query": query, "results": results, "mode": mode, "top_k": top_k}

@app.get("/v1/objectives/search")
async def search_objectives(
    query: str,
    top_k: int = Query(10, ge=1, le=50),
    mode: Literal["dense", "sparse", "hybrid"] = "hybrid",
    alpha: float = Query(0.25, ge=0.0, le=1.0)
):
    scores = await get_search_scores(query, mode, alpha, is_course_level=False)
    
    top_indices = np.argsort(-scores)[:top_k]
    results = [{
        "course_id": objective_data[i]["course_id"], 
        "title": objective_data[i]["title"], 
        "objective": objective_data[i]["objective"], 
        "score": float(scores[i])
    } for i in top_indices]

    return {"query": query, "results": results, "mode": mode, "top_k": top_k}

@app.get("/v1/health")
def health_check():
    return {"status": "ok", "index_sizes": {"courses": len(course_data), "objectives": len(objective_data)}}