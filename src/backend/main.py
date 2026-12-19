from fastapi import FastAPI, Depends, HTTPException, Request, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from types import SimpleNamespace
from typing import List, Optional
import os
import time
from datetime import datetime, timedelta
from jose import JWTError, jwt
from passlib.context import CryptContext

from database import get_db as legacy_get_db, engine, init_database
from services.errors import ServiceError
from services.policy import evaluate_range
from rest_tenant import (
    anonymous_session,
    is_governed_mutation_error,
    single_establishment_id,
    tenant_mode,
    tenant_session,
)
from models import User, Organization, UsageLog, TemperatureLog, Product, Supplier, CleaningPlan, RoomCleaning, MaterialReception, Configuration, Incident, BatchTracking, CleaningRecord, UserTemperatureRange
from schemas import *

app = FastAPI(title="AI-HACCP Platform", version="1.0.0")

# Serverless compatibility
try:
    from mangum import Mangum
    handler = Mangum(app)
except ImportError:
    pass

# Initialize database on startup
@app.on_event("startup")
async def startup_event():
    if tenant_mode():
        # Req 2.4: refuse to start when the REST role is a superuser, has BYPASSRLS or owns tables.
        from services.uow import check_role_safety
        check_role_safety()
    init_database()
    if not tenant_mode():
        # Ensure admin user exists (bootstrap path: DATABASE_URL, no tenant context).
        # Skipped in tenant mode: haccp_app cannot write organizations without a tenant (RLS).
        db = next(legacy_get_db())
        try:
            ensure_admin_user(db)
            print("Admin user ensured")
        except Exception as e:
            print(f"Warning: Could not ensure admin user: {e}")
        finally:
            db.close()
    print("Database initialized successfully")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"],
    allow_headers=["*"],
)

security = HTTPBearer()
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

SECRET_KEY = os.getenv("JWT_SECRET", "your-secret-key")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 30

from pricing_utils import log_usage
from fastapi import Request
from fastapi.responses import Response

@app.options("/{path:path}")
async def options_handler(request: Request, path: str):
    """Handle CORS preflight requests"""
    return Response(
        status_code=200,
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS, PATCH",
            "Access-Control-Allow-Headers": "*",
            "Access-Control-Allow-Credentials": "true",
        }
    )

def _token_identity(request: Request):
    """(user_id, organization_id) from a valid bearer token, else None."""
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return int(payload["sub"]), int(payload["org"])
    except (JWTError, KeyError, TypeError, ValueError):
        return None


def get_db(request: Request):
    """Database session for one REST request.

    With DATABASE_URL_APP configured, the session runs as the application role under
    row-level security, in the tenant context of the user in the JWT (`unit_of_work`).
    A request without a usable token gets a session with no tenant context, which sees
    no tenant rows. Without DATABASE_URL_APP (SQLite, local runs) this is the legacy session.
    """
    if not tenant_mode():
        yield from legacy_get_db()
        return
    identity = _token_identity(request)
    scope = anonymous_session() if identity is None else tenant_session(*identity)
    try:
        with scope as session:
            yield session
    except ServiceError as exc:
        raise HTTPException(status_code=503, detail="Database unavailable") from exc


def get_bootstrap_db(request: Request):
    """Session for the unauthenticated bootstrap endpoints (create organization or user, SSO).

    They have no tenant yet, so they use the legacy DATABASE_URL connection.
    """
    yield from legacy_get_db()


def _log_usage_for(db: Session, user, action: str, execution_time: float):
    """Usage logging for login endpoints, which run before a tenant context exists."""
    if tenant_mode():
        with tenant_session(user.id, user.organization_id) as tenant_db:
            log_usage(tenant_db, user.id, user.organization_id, action, execution_time=execution_time)
    else:
        log_usage(db, user.id, user.organization_id, action, execution_time=execution_time)


def _commit_or_conflict(db: Session):
    """Commit a legacy PUT or DELETE. A governed row is append-only: answer 409 (Req 18.6).

    Any other database error is raised unchanged, and legacy rows behave as before.
    """
    try:
        db.commit()
    except DBAPIError as exc:
        db.rollback()
        if is_governed_mutation_error(exc):
            raise HTTPException(
                status_code=409,
                detail="This record is governed and append-only. Use a correction instead.",
            ) from exc
        raise


def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security), db: Session = Depends(get_db)):
    try:
        payload = jwt.decode(credentials.credentials, SECRET_KEY, algorithms=[ALGORITHM])
        user_id_str = payload.get("sub")
        if user_id_str is None:
            raise HTTPException(status_code=401, detail="Invalid token")
        user_id = int(user_id_str)
    except JWTError:
        raise HTTPException(status_code=401, detail="Invalid token")
    
    user = db.query(User).filter(User.id == user_id).first()
    if user is None:
        raise HTTPException(status_code=401, detail="User not found")
    if user.is_active is False:
        raise HTTPException(status_code=401, detail="Account disabled")
    return user

def ensure_admin_user(db: Session):
    """Ensure admin user exists, create if not"""
    admin_user = db.query(User).filter(User.email == "admin@ai-automorph.com").first()
    if not admin_user:
        from models import Organization
        import hashlib
        
        # Create demo organization if it doesn't exist
        org = db.query(Organization).filter(Organization.name == "Demo Restaurant").first()
        if not org:
            org = Organization(name="Demo Restaurant", type="restaurant")
            db.add(org)
            db.commit()
            db.refresh(org)
        
        # Create admin user with simple hash
        simple_hash = hashlib.sha256("password".encode()).hexdigest()
        admin_user = User(
            email="admin@ai-automorph.com",
            password_hash=simple_hash,
            name="Admin User",
            role="admin",
            organization_id=org.id
        )
        db.add(admin_user)
        db.commit()
        db.refresh(admin_user)

@app.post("/auth/login")
async def login(credentials: UserLogin, db: Session = Depends(get_db)):
    start_time = time.time()
    
    if tenant_mode():
        # No tenant yet: look the user up through the SECURITY DEFINER function.
        row = db.execute(
            text("SELECT * FROM auth_find_user(:u)"), {"u": credentials.email}
        ).mappings().first()
        user = SimpleNamespace(**row) if row else None
    else:
        # Ensure admin user exists
        ensure_admin_user(db)

        # Handle both email and username login
        user = db.query(User).filter(
            (User.email == credentials.email) | 
            (User.email == "admin@ai-automorph.com" and credentials.email.lower() == "admin")
        ).first()
    if not user:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    
    # Handle both bcrypt and simple hash (for demo user)
    password_valid = False
    try:
        # Try bcrypt first
        password_valid = pwd_context.verify(credentials.password, user.password_hash)
    except:
        # Fallback to simple hash for demo user
        import hashlib
        simple_hash = hashlib.sha256(credentials.password.encode()).hexdigest()
        password_valid = (simple_hash == user.password_hash)
    
    if not password_valid:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    if getattr(user, "is_active", True) is False:
        raise HTTPException(status_code=403, detail="Account disabled")
    
    access_token = jwt.encode(
        {"sub": str(user.id), "org": user.organization_id,
         "exp": datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)},
        SECRET_KEY, algorithm=ALGORITHM
    )
    
    execution_time = time.time() - start_time
    _log_usage_for(db, user, "login", execution_time)
    return {
        "access_token": access_token, 
        "token_type": "bearer", 
        "user": {
            "id": user.id,
            "email": user.email,
            "name": user.name,
            "role": user.role,
            "organization_id": user.organization_id,
            "is_active": user.is_active
        }
    }

@app.post("/sso/callback", include_in_schema=False)
async def sso_callback_form_post(request: Request):
    """Receive the provider's auto-submitted form POST and hand the token to the SPA.

    The React frontend is served as static files and cannot accept a POST. nginx routes
    POST /sso/callback here, and the 303 turns it into a GET that the SPA handles.
    """
    from urllib.parse import parse_qs, urlencode
    from fastapi.responses import RedirectResponse

    raw = (await request.body())[:16384].decode("utf-8", errors="ignore")
    form = parse_qs(raw)
    params = {k: form[k][0] for k in ("token", "sso_token", "access_token", "id_token", "code")
              if form.get(k) and form[k][0]}
    # Behind the platform proxy the app lives under a path prefix, which Traefik's
    # stripPrefix reports in X-Forwarded-Prefix. Accept only plain path segments so
    # the header cannot turn the redirect into an open redirect ("//evil.example").
    import re
    prefix = request.headers.get("x-forwarded-prefix", "").rstrip("/")
    if not re.fullmatch(r"(/[A-Za-z0-9._-]+)*", prefix):
        prefix = ""
    target = prefix + "/sso/callback" + ("?" + urlencode(params) if params else "")
    return RedirectResponse(target, status_code=303,
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@app.post("/auth/sso")
async def sso_login(sso_data: dict, db: Session = Depends(get_bootstrap_db)):
    """SSO authentication endpoint"""
    start_time = time.time()
    print(f"SSO login attempt with data: {sso_data}")
    
    # Handle both sso_token and token parameters
    sso_token = sso_data.get("sso_token") or sso_data.get("token")
    if not sso_token:
        print("No SSO token provided")
        raise HTTPException(status_code=400, detail="SSO token required")
    
    print(f"Processing SSO token: {sso_token[:50]}...")
    
    # For now, let's create a simple fallback user for testing
    # This bypasses SSO validation temporarily
    user_info = {
        "email": "sso_user@demo.com",
        "username": "SSO Demo User",
        "first_name": "SSO",
        "last_name": "User"
    }
    
    print(f"Using fallback user info: {user_info}")
    
    # Find or create user
    if tenant_mode():
        # Running as the RLS-restricted application role: it cannot insert organizations
        # or users without a tenant context. Migration 0008 seeds the SSO user, so look it
        # up through the SECURITY DEFINER function, as /auth/login does.
        row = db.execute(
            text("SELECT * FROM auth_find_user(:u)"), {"u": user_info["email"]}
        ).mappings().first()
        if row is None:
            raise HTTPException(
                status_code=503,
                detail="SSO user is not provisioned. Run the database migrations (alembic upgrade head).",
            )
        user = SimpleNamespace(**row)
    else:
        user = db.query(User).filter(User.email == user_info["email"]).first()
    if not tenant_mode() and not user:
        print("Creating new SSO user")
        # Create organization if needed
        org = db.query(Organization).filter(Organization.name == "SSO Users").first()
        if not org:
            org = Organization(name="SSO Users", type="restaurant")
            db.add(org)
            db.commit()
            db.refresh(org)
        
        # Create new user from SSO data
        user = User(
            email=user_info["email"],
            password_hash="sso_user",
            name=f"{user_info.get('first_name', '')} {user_info.get('last_name', '')}".strip() or user_info.get("username", "SSO User"),
            role="user",
            organization_id=org.id
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        print(f"Created user with ID: {user.id}")
    else:
        print(f"Found existing user with ID: {user.id}")
    
    # Generate JWT token
    access_token = jwt.encode(
        {"sub": str(user.id), "org": user.organization_id,
         "exp": datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)},
        SECRET_KEY, algorithm=ALGORITHM
    )
    
    execution_time = time.time() - start_time
    _log_usage_for(db, user, "sso_login", execution_time)
    
    result = {
        "access_token": access_token,
        "token_type": "bearer",
        "user": {
            "id": user.id,
            "email": user.email,
            "name": user.name,
            "role": user.role,
            "organization_id": user.organization_id,
            "is_active": user.is_active
        }
    }
    
    print(f"SSO login successful, returning: {result}")
    return result

@app.post("/organizations", response_model=OrganizationResponse)
async def create_organization(org: OrganizationCreate, db: Session = Depends(get_bootstrap_db)):
    db_org = Organization(**org.dict())
    db.add(db_org)
    db.commit()
    db.refresh(db_org)
    return db_org

@app.post("/users", response_model=UserResponse)
async def create_user(user: UserCreate, db: Session = Depends(get_bootstrap_db)):
    hashed_password = pwd_context.hash(user.password)
    db_user = User(
        email=user.email,
        password_hash=hashed_password,
        name=user.name,
        role=user.role,
        organization_id=user.organization_id
    )
    db.add(db_user)
    db.commit()
    db.refresh(db_user)
    return db_user

_RANGE_CATEGORIES = ("refrigerated", "frozen", "ambient")


def _compute_is_within_limits(db: Session, user, temp_log) -> Optional[bool]:
    """Compliance of a reading against the caller's confirmed legacy range (Req 9.5, 9.6, 14.5).

    The category is the one named in `equipment_id` or `location`. The result is None
    (NULL) unless that category is confirmed and has both limits. No limit is hardcoded.
    """
    haystack = " ".join(filter(None, [temp_log.equipment_id, temp_log.location])).lower()
    category = next((c for c in _RANGE_CATEGORIES if c in haystack), None)
    if category is None:
        return None
    row = db.query(UserTemperatureRange).filter(UserTemperatureRange.user_id == user.id).first()
    if row is None or getattr(row, f"{category}_unconfirmed"):
        return None
    lo, hi = getattr(row, f"{category}_min"), getattr(row, f"{category}_max")
    if lo is None or hi is None:
        return None
    return evaluate_range(temp_log.temperature, lo, hi).compliant


@app.post("/temperature-logs", response_model=TemperatureLogResponse)
async def create_temperature_log(
    temp_log: TemperatureLogCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    db_log = TemperatureLog(
        organization_id=current_user.organization_id,
        establishment_id=single_establishment_id(db),
        recorded_by=current_user.id,
        **{**temp_log.dict(), "is_within_limits": _compute_is_within_limits(db, current_user, temp_log)}
    )
    db.add(db_log)
    db.commit()
    db.refresh(db_log)
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "temperature_log", execution_time=execution_time)
    return db_log

@app.get("/temperature-logs", response_model=List[TemperatureLogResponse])
async def get_temperature_logs(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    logs = db.query(TemperatureLog).filter(
        TemperatureLog.organization_id == current_user.organization_id
    ).order_by(TemperatureLog.created_at.desc()).limit(100).all()
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "data_query", execution_time=execution_time)
    return logs

@app.get("/temperature-locations")
async def get_temperature_locations(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    locations = db.query(TemperatureLog.location).filter(
        TemperatureLog.organization_id == current_user.organization_id
    ).distinct().all()
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "data_query", execution_time=execution_time)
    return [location[0] for location in locations]

@app.put("/temperature-logs/{log_id}", response_model=TemperatureLogResponse)
async def update_temperature_log(
    log_id: int,
    temp_log: TemperatureLogCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    db_log = db.query(TemperatureLog).filter(
        TemperatureLog.id == log_id,
        TemperatureLog.organization_id == current_user.organization_id
    ).first()
    
    if not db_log:
        raise HTTPException(status_code=404, detail="Temperature log not found")
    
    values = {**temp_log.dict(), "is_within_limits": _compute_is_within_limits(db, current_user, temp_log)}
    for field, value in values.items():
        setattr(db_log, field, value)
    
    _commit_or_conflict(db)
    db.refresh(db_log)
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "temperature_log_update", execution_time=execution_time)
    return db_log

@app.delete("/temperature-logs/{log_id}")
async def delete_temperature_log(
    log_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    db_log = db.query(TemperatureLog).filter(
        TemperatureLog.id == log_id,
        TemperatureLog.organization_id == current_user.organization_id
    ).first()
    
    if not db_log:
        raise HTTPException(status_code=404, detail="Temperature log not found")
    
    db.delete(db_log)
    _commit_or_conflict(db)
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "temperature_log_delete", execution_time=execution_time)
    return {"message": "Temperature log deleted successfully"}

@app.post("/products", response_model=ProductResponse)
async def create_product(
    product: ProductCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    db_product = Product(
        organization_id=current_user.organization_id,
        **product.dict()
    )
    db.add(db_product)
    db.commit()
    db.refresh(db_product)
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "product_create", execution_time=execution_time)
    return db_product

@app.get("/products", response_model=List[ProductResponse])
async def get_products(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    products = db.query(Product).filter(
        Product.organization_id == current_user.organization_id
    ).all()
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "data_query", execution_time=execution_time)
    return products

@app.patch("/products/{product_id}", response_model=ProductResponse)
async def update_product(
    product_id: int,
    product: ProductCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    db_product = db.query(Product).filter(
        Product.id == product_id,
        Product.organization_id == current_user.organization_id
    ).first()
    
    if not db_product:
        raise HTTPException(status_code=404, detail="Product not found")
    
    for field, value in product.dict().items():
        setattr(db_product, field, value)
    
    db.commit()
    db.refresh(db_product)
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "product_update", execution_time=execution_time)
    return db_product

@app.post("/suppliers", response_model=SupplierResponse)
async def create_supplier(
    supplier: SupplierCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    db_supplier = Supplier(
        organization_id=current_user.organization_id,
        **supplier.dict()
    )
    db.add(db_supplier)
    db.commit()
    db.refresh(db_supplier)
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "supplier_create", execution_time=execution_time)
    return db_supplier

@app.get("/suppliers", response_model=List[SupplierResponse])
async def get_suppliers(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    suppliers = db.query(Supplier).filter(
        Supplier.organization_id == current_user.organization_id
    ).all()
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "data_query", execution_time=execution_time)
    return suppliers

@app.get("/usage-report")
async def get_usage_report(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get cost usage report for the organization"""
    from sqlalchemy import func
    
    total_cost = db.query(func.sum(UsageLog.resource_used)).filter(
        UsageLog.organization_id == current_user.organization_id
    ).scalar() or 0
    
    monthly_cost = db.query(func.sum(UsageLog.resource_used)).filter(
        UsageLog.organization_id == current_user.organization_id,
        UsageLog.created_at >= datetime.utcnow() - timedelta(days=30)
    ).scalar() or 0
    
    usage_by_type = db.query(
        UsageLog.action_type,
        func.sum(UsageLog.resource_used).label('total_cost'),
        func.count(UsageLog.id).label('count'),
        func.avg(UsageLog.execution_time).label('avg_execution_time')
    ).filter(
        UsageLog.organization_id == current_user.organization_id
    ).group_by(UsageLog.action_type).all()
    
    return {
        "total_cost": float(total_cost),
        "monthly_cost": float(monthly_cost),
        "usage_breakdown": [
            {
                "action": item.action_type, 
                "cost": float(item.total_cost), 
                "count": item.count,
                "avg_execution_time": float(item.avg_execution_time) if item.avg_execution_time else None
            }
            for item in usage_by_type
        ]
    }

@app.post("/cleaning-plans", response_model=CleaningPlanResponse)
async def create_cleaning_plan(
    plan: CleaningPlanCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    db_plan = CleaningPlan(
        organization_id=current_user.organization_id,
        **plan.dict()
    )
    db.add(db_plan)
    db.commit()
    db.refresh(db_plan)
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "cleaning_plan_create", execution_time=execution_time)
    return db_plan

@app.get("/cleaning-plans", response_model=List[CleaningPlanResponse])
async def get_cleaning_plans(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    plans = db.query(CleaningPlan).filter(
        CleaningPlan.organization_id == current_user.organization_id
    ).all()
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "data_query", execution_time=execution_time)
    return plans

@app.post("/room-cleaning", response_model=RoomCleaningResponse)
async def mark_room_cleaned(
    cleaning: RoomCleaningCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    db_cleaning = RoomCleaning(
        organization_id=current_user.organization_id,
        cleaned_by=current_user.id,
        **cleaning.dict()
    )
    db.add(db_cleaning)
    db.commit()
    db.refresh(db_cleaning)
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "room_cleaning", execution_time=execution_time)
    return db_cleaning

@app.get("/room-cleanings/{plan_id}", response_model=List[RoomCleaningResponse])
async def get_room_cleanings(
    plan_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    cleanings = db.query(RoomCleaning).filter(
        RoomCleaning.organization_id == current_user.organization_id,
        RoomCleaning.cleaning_plan_id == plan_id
    ).order_by(RoomCleaning.cleaned_at.desc()).all()
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "data_query", execution_time=execution_time)
    return cleanings

@app.get("/help")
async def help_page():
    """Serve help documentation"""
    return {
        "title": "AI-HACCP Help & User Guide",
        "version": "1.0.0",
        "sections": [
            {
                "title": "Getting Started",
                "content": "Login with admin@ai-automorph.com / password to access the demo"
            },
            {
                "title": "Temperature Monitoring",
                "content": "Log temperatures for food safety compliance. Compliance is evaluated only against limits you have set and confirmed (see GET /temperature-ranges)."
            },
            {
                "title": "AI Assistant",
                "content": "Use natural language commands like 'Log temperature of 3 degrees in walk-in cooler'"
            },
            {
                "title": "Cleaning Management",
                "content": "Create visual cleaning plans and click rooms to mark them as cleaned"
            },
            {
                "title": "Material Reception",
                "content": "AI-powered material reception with barcode scanning and image recognition. Take photos to automatically extract product information."
            }
        ],
        "quick_commands": [
            "Log temperature of 3 degrees in walk-in cooler",
            "Add product Fresh Salmon with fish allergens",
            "Receive 2.5kg chicken breast from supplier 1",
            "Clean kitchen room",
            "What's our compliance status?",
            "Show usage report"
        ]
    }

@app.post("/material-reception", response_model=MaterialReceptionResponse)
async def create_material_reception(
    reception: MaterialReceptionCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    from ai_vision import ai_vision_service
    import base64
    import os
    
    # Process AI image analysis if image provided
    ai_analysis = None
    image_path = None
    
    if reception.image_data:
        try:
            # Analyze image with AI
            ai_result = ai_vision_service.analyze_reception_image(reception.image_data)
            ai_analysis = ai_result
            
            # Save image file
            image_dir = "uploads/reception_images"
            os.makedirs(image_dir, exist_ok=True)
            
            # Decode and save image
            image_data = base64.b64decode(reception.image_data.split(',')[1] if ',' in reception.image_data else reception.image_data)
            image_filename = f"reception_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.jpg"
            image_path = os.path.join(image_dir, image_filename)
            
            with open(image_path, 'wb') as f:
                f.write(image_data)
                
        except Exception as e:
            # Continue without AI analysis if it fails
            ai_analysis = {"error": str(e), "success": False}
    
    # Create reception record
    db_reception = MaterialReception(
        organization_id=current_user.organization_id,
        received_by=current_user.id,
        supplier_id=reception.supplier_id,
        product_name=reception.product_name,
        category=reception.category,
        barcode=reception.barcode,
        quantity=reception.quantity,
        unit=reception.unit,
        expiry_date=reception.expiry_date,
        batch_number=reception.batch_number,
        temperature_on_arrival=reception.temperature_on_arrival,
        quality_notes=reception.quality_notes,
        image_path=image_path,
        ai_analysis=ai_analysis
    )
    
    db.add(db_reception)
    db.commit()
    db.refresh(db_reception)
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "material_reception", execution_time=execution_time)
    return db_reception

@app.get("/material-receptions", response_model=List[MaterialReceptionResponse])
async def get_material_receptions(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    receptions = db.query(MaterialReception).filter(
        MaterialReception.organization_id == current_user.organization_id
    ).order_by(MaterialReception.received_at.desc()).limit(100).all()
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "data_query", execution_time=execution_time)
    return receptions

@app.patch("/material-receptions/{reception_id}", response_model=MaterialReceptionResponse)
async def update_material_reception(
    reception_id: int,
    reception: MaterialReceptionCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    db_reception = db.query(MaterialReception).filter(
        MaterialReception.id == reception_id,
        MaterialReception.organization_id == current_user.organization_id
    ).first()
    
    if not db_reception:
        raise HTTPException(status_code=404, detail="Material reception not found")
    
    for field, value in reception.dict(exclude_unset=True).items():
        if field != 'image_data':  # Skip image_data for updates
            setattr(db_reception, field, value)
    
    db.commit()
    db.refresh(db_reception)
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "material_reception_update", execution_time=execution_time)
    return db_reception

@app.post("/analyze-reception-image")
async def analyze_reception_image(
    image_data: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    from ai_vision import ai_vision_service
    
    try:
        result = ai_vision_service.analyze_reception_image(image_data.get("image", ""))
        execution_time = time.time() - start_time
        log_usage(db, current_user.id, current_user.organization_id, "ai_image_analysis", execution_time=execution_time)
        return result
    except Exception as e:
        return {"success": False, "error": str(e)}

def require_admin(current_user: User = Depends(get_current_user)):
    if current_user.role != 'admin':
        raise HTTPException(status_code=403, detail="Admin access required")
    return current_user

@app.get("/configuration", response_model=List[ConfigurationResponse])
async def get_configuration_parameters(
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    parameters = db.query(Configuration).all()
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "config_query", execution_time=execution_time)
    return parameters

@app.put("/configuration/{param_id}", response_model=ConfigurationResponse)
async def update_configuration_parameter(
    param_id: int,
    config_update: ConfigurationUpdate,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    parameter = db.query(Configuration).filter(Configuration.id == param_id).first()
    if not parameter:
        raise HTTPException(status_code=404, detail="Configuration parameter not found")
    
    parameter.value = config_update.value
    parameter.updated_at = datetime.utcnow()
    
    db.commit()
    db.refresh(parameter)
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "config_update", execution_time=execution_time)
    return parameter

@app.get("/temperature-ranges", response_model=UserTemperatureRangeResponse)
async def get_temperature_ranges(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get user-specific temperature ranges"""
    start_time = time.time()
    
    user_ranges = db.query(UserTemperatureRange).filter(
        UserTemperatureRange.user_id == current_user.id
    ).first()
    
    # Create default ranges if none exist
    if not user_ranges:
        user_ranges = UserTemperatureRange(
            user_id=current_user.id,
            organization_id=current_user.organization_id
        )
        db.add(user_ranges)
        db.commit()
        db.refresh(user_ranges)
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "data_query", execution_time=execution_time)
    return user_ranges

@app.put("/temperature-ranges", response_model=UserTemperatureRangeResponse)
async def update_temperature_ranges(
    ranges: UserTemperatureRangeCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Update user-specific temperature ranges"""
    start_time = time.time()
    
    user_ranges = db.query(UserTemperatureRange).filter(
        UserTemperatureRange.user_id == current_user.id
    ).first()
    
    if not user_ranges:
        user_ranges = UserTemperatureRange(
            user_id=current_user.id,
            organization_id=current_user.organization_id,
            **ranges.dict()
        )
        db.add(user_ranges)
    else:
        for field, value in ranges.dict(exclude_unset=True).items():
            setattr(user_ranges, field, value)
        user_ranges.updated_at = datetime.utcnow()
    
    db.commit()
    db.refresh(user_ranges)
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "config_update", execution_time=execution_time)
    return user_ranges

class TemperatureRangeConfirm(BaseModel):
    categories: Optional[List[str]] = None  # default: every category


@app.post("/temperature-ranges/confirm", response_model=UserTemperatureRangeResponse)
async def confirm_temperature_ranges(
    body: Optional[TemperatureRangeConfirm] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Confirm the caller's temperature ranges. Manager and Client_Admin only (Req 9.9)."""
    from migrations.role_mapping import map_role
    if map_role(current_user.role) not in ("manager", "client_admin"):
        raise HTTPException(status_code=403, detail="Manager or Client_Admin access required")
    start_time = time.time()
    categories = (body.categories if body and body.categories else list(_RANGE_CATEGORIES))
    bad = [c for c in categories if c not in _RANGE_CATEGORIES]
    if bad:
        raise HTTPException(status_code=422, detail=f"Unknown categories: {', '.join(bad)}")
    user_ranges = db.query(UserTemperatureRange).filter(
        UserTemperatureRange.user_id == current_user.id
    ).first()
    if user_ranges is None:
        raise HTTPException(status_code=404, detail="No temperature ranges to confirm")
    for c in categories:
        if getattr(user_ranges, f"{c}_min") is None and getattr(user_ranges, f"{c}_max") is None:
            continue  # nothing to confirm without limits
        setattr(user_ranges, f"{c}_unconfirmed", False)
    user_ranges.confirmed_by = current_user.id
    user_ranges.confirmed_at = datetime.utcnow()
    db.commit()
    db.refresh(user_ranges)
    log_usage(db, current_user.id, current_user.organization_id, "config_update",
              execution_time=time.time() - start_time)
    return user_ranges

# Incident Management
@app.post("/incidents", response_model=IncidentResponse)
async def create_incident(
    incident: IncidentCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    db_incident = Incident(
        organization_id=current_user.organization_id,
        establishment_id=single_establishment_id(db),
        reported_by=current_user.id,
        **incident.dict()
    )
    db.add(db_incident)
    db.commit()
    db.refresh(db_incident)
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "incident_create", execution_time=execution_time)
    return db_incident

@app.get("/incidents", response_model=List[IncidentResponse])
async def get_incidents(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    incidents = db.query(Incident).filter(
        Incident.organization_id == current_user.organization_id
    ).order_by(Incident.created_at.desc()).all()
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "data_query", execution_time=execution_time)
    return incidents

# Batch Tracking
@app.post("/batch-tracking", response_model=BatchTrackingResponse)
async def create_batch_tracking(
    batch: BatchTrackingCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    db_batch = BatchTracking(
        organization_id=current_user.organization_id,
        **batch.dict()
    )
    db.add(db_batch)
    db.commit()
    db.refresh(db_batch)
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "batch_tracking_create", execution_time=execution_time)
    return db_batch

@app.get("/batch-tracking", response_model=List[BatchTrackingResponse])
async def get_batch_tracking(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    batches = db.query(BatchTracking).filter(
        BatchTracking.organization_id == current_user.organization_id
    ).order_by(BatchTracking.created_at.desc()).all()
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "data_query", execution_time=execution_time)
    return batches

# Cleaning Records
@app.post("/cleaning-records", response_model=CleaningRecordResponse)
async def create_cleaning_record(
    record: CleaningRecordCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    db_record = CleaningRecord(
        organization_id=current_user.organization_id,
        establishment_id=single_establishment_id(db),
        performed_by=current_user.id,
        **record.dict()
    )
    db.add(db_record)
    db.commit()
    db.refresh(db_record)
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "cleaning_record_create", execution_time=execution_time)
    return db_record

@app.get("/cleaning-records", response_model=List[CleaningRecordResponse])
async def get_cleaning_records(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    start_time = time.time()
    
    records = db.query(CleaningRecord).filter(
        CleaningRecord.organization_id == current_user.organization_id
    ).order_by(CleaningRecord.created_at.desc()).all()
    
    execution_time = time.time() - start_time
    log_usage(db, current_user.id, current_user.organization_id, "data_query", execution_time=execution_time)
    return records

@app.get("/health")
async def health_check():
    return {"status": "healthy", "timestamp": datetime.utcnow()}

@app.get("/debug/sso")
async def debug_sso(token: str = None):
    """Debug SSO token processing"""
    if not token:
        return {"error": "No token provided", "usage": "?token=your_token_here"}
    
    try:
        # Try to decode without verification
        payload = jwt.decode(token, options={"verify_signature": False})
        return {
            "token_received": token[:50] + "...",
            "decoded_payload": payload,
            "status": "success"
        }
    except Exception as e:
        return {
            "token_received": token[:50] + "...",
            "error": str(e),
            "status": "failed"
        }

# ---------------------------------------------------------------------------
# Admin user management. Every query is scoped to the admin's own organization.
# ---------------------------------------------------------------------------
ADMIN_USER_ROLES = ("admin", "manager", "user")


def _check_role(role: str) -> str:
    if role not in ADMIN_USER_ROLES:
        raise HTTPException(status_code=422, detail=f"Role must be one of: {', '.join(ADMIN_USER_ROLES)}")
    return role


def _get_org_user(db: Session, admin: User, user_id: int) -> User:
    target = db.query(User).filter(
        User.id == user_id, User.organization_id == admin.organization_id
    ).first()
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    return target


def _other_active_admins(db: Session, admin: User, excluding_id: int) -> int:
    return db.query(User).filter(
        User.organization_id == admin.organization_id,
        User.role == "admin",
        User.is_active.is_(True),
        User.id != excluding_id,
    ).count()


def _encode_mcp_scopes(scopes: Optional[List[str]]) -> Optional[str]:
    """List of MCP scopes -> users.mcp_scopes. None keeps every permission."""
    from oauth.settings import SUPPORTED_SCOPES
    if scopes is None:
        return None
    unknown = [s for s in scopes if s not in SUPPORTED_SCOPES]
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown MCP permission: {', '.join(unknown)}")
    return " ".join(s for s in SUPPORTED_SCOPES if s in set(scopes))


def _admin_user_out(user: User) -> dict:
    from oauth.settings import SUPPORTED_SCOPES
    stored = user.mcp_scopes
    scopes = list(SUPPORTED_SCOPES) if stored is None else [s for s in SUPPORTED_SCOPES if s in stored.split()]
    return {
        "id": user.id, "email": user.email, "name": user.name, "role": user.role,
        "organization_id": user.organization_id, "is_active": user.is_active,
        "created_at": user.created_at, "mcp_scopes": scopes,
    }


@app.get("/admin/mcp-scopes", response_model=List[str])
async def admin_list_mcp_scopes(admin: User = Depends(require_admin)):
    from oauth.settings import SUPPORTED_SCOPES
    return list(SUPPORTED_SCOPES)


@app.get("/admin/users", response_model=List[AdminUserResponse])
async def admin_list_users(admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    users = db.query(User).filter(User.organization_id == admin.organization_id).order_by(User.id).all()
    return [_admin_user_out(u) for u in users]


@app.post("/admin/users", response_model=AdminUserResponse, status_code=201)
async def admin_create_user(payload: AdminUserCreate, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    _check_role(payload.role)
    if db.query(User).filter(User.email == payload.email).first():
        raise HTTPException(status_code=409, detail="A user with this email already exists")
    new_user = User(
        email=payload.email,
        password_hash=pwd_context.hash(payload.password),
        name=payload.name,
        role=payload.role,
        organization_id=admin.organization_id,
        is_active=payload.is_active,
        mcp_scopes=_encode_mcp_scopes(payload.mcp_scopes),
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    return _admin_user_out(new_user)


@app.put("/admin/users/{user_id}", response_model=AdminUserResponse)
async def admin_update_user(user_id: int, payload: AdminUserUpdate, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    target = _get_org_user(db, admin, user_id)
    data = payload.dict(exclude_unset=True)
    if "role" in data:
        _check_role(data["role"])
    demoting = target.role == "admin" and (data.get("role", "admin") != "admin" or data.get("is_active", True) is False)
    if demoting and _other_active_admins(db, admin, target.id) == 0:
        raise HTTPException(status_code=409, detail="The organization must keep at least one active admin")
    if "email" in data and data["email"] != target.email:
        if db.query(User).filter(User.email == data["email"]).first():
            raise HTTPException(status_code=409, detail="A user with this email already exists")
        target.email = data["email"]
    if data.get("name") is not None:
        target.name = data["name"]
    if "role" in data:
        target.role = data["role"]
    if data.get("is_active") is not None:
        target.is_active = data["is_active"]
    if data.get("password"):
        target.password_hash = pwd_context.hash(data["password"])
    if "mcp_scopes" in data:
        target.mcp_scopes = _encode_mcp_scopes(data["mcp_scopes"])
    db.commit()
    db.refresh(target)
    return _admin_user_out(target)


@app.delete("/admin/users/{user_id}", status_code=204)
async def admin_delete_user(user_id: int, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    if user_id == admin.id:
        raise HTTPException(status_code=409, detail="You cannot delete your own account")
    target = _get_org_user(db, admin, user_id)
    if target.role == "admin" and _other_active_admins(db, admin, target.id) == 0:
        raise HTTPException(status_code=409, detail="The organization must keep at least one active admin")
    try:
        db.delete(target)
        db.commit()
    except DBAPIError:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="This user has recorded data and cannot be deleted. Deactivate the account instead.",
        )
    return Response(status_code=204)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=9001)