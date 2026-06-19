"""
Seller authentication endpoints.

POST /auth/seller/signup         — public registration (company required)
POST /auth/seller-buyer/signup   — registration as both seller and buyer
POST /auth/seller/login          — login, validates seller role
POST /auth/seller/logout         — invalidate session
"""
# See app/routers/auth/buyer.py for why `from __future__ import annotations`
# is intentionally omitted from this file (SlowAPI + FastAPI forward-ref).
import asyncpg
from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response, status

from app.core.cookies import clear_auth_cookies, set_auth_cookies
from app.core.email_validation import is_company_email
from app.core.rate_limit import AUTH_LIMIT, limiter
from app.deps import CurrentUser, DbConn, get_db
from app.schemas.auth import (
    AuthTokenResponse,
    BuyerSellerSignupRequest,
    LoginRequest,
    MessageResponse,
    SellerSignupRequest,
)
from app.services.auth_service import (
    create_user_with_profile,
    login_user,
    logout_user,
)

router = APIRouter(tags=["Auth — Seller"])


@router.post(
    "/seller/signup",
    response_model=MessageResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register as a seller",
    description=(
        "Creates a seller account. "
        "Company name and registration number are required — "
        "sellers list high-value industrial assets on the platform."
    ),
)
@limiter.limit(AUTH_LIMIT)
async def seller_signup(
    request: Request,
    payload: SellerSignupRequest = Body(...),
    db: asyncpg.Connection = Depends(get_db),
):
    if not is_company_email(payload.email):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Only company email addresses are accepted. "
                "Personal email providers (Gmail, Yahoo, Outlook, etc.) are not allowed."
            ),
        )

    await create_user_with_profile(
        db=db,
        email=payload.email,
        password=payload.password,
        full_name=payload.full_name,
        company_name=payload.company_name,
        company_reg_no=payload.company_reg_no,
        phone=payload.phone,
        country=payload.country,
        roles=["seller"],
        request=request,
    )

    return MessageResponse(
        message="Seller account created successfully.",
        detail=(
            "Your account is pending review. "
            "Upload your first product listing to begin the approval process "
            "and our team will review your account."
        ),
    )


@router.post(
    "/seller-buyer/signup",
    response_model=MessageResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register as both seller and buyer",
    description=(
        "For maritime companies that both sell and purchase assets. "
        "Creates account with roles=['seller', 'buyer']. "
        "Company details are required. "
        "Buyer capabilities require KYC verification after signup."
    ),
)
@limiter.limit(AUTH_LIMIT)
async def seller_buyer_signup(
    request: Request,
    payload: BuyerSellerSignupRequest = Body(...),
    db: asyncpg.Connection = Depends(get_db),
):
    if not is_company_email(payload.email):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Only company email addresses are accepted. "
                "Personal email providers (Gmail, Yahoo, Outlook, etc.) are not allowed."
            ),
        )

    await create_user_with_profile(
        db=db,
        email=payload.email,
        password=payload.password,
        full_name=payload.full_name,
        company_name=payload.company_name,
        company_reg_no=payload.company_reg_no,
        phone=payload.phone,
        country=payload.country,
        roles=["seller", "buyer"],
        request=request,
    )

    return MessageResponse(
        message="Account created successfully with seller and buyer access.",
        detail=(
            "Your account is pending review. "
            "Upload a product listing or submit a purchase request to begin the approval process "
            "and our team will review your account."
        ),
    )


@router.post(
    "/seller/login",
    response_model=AuthTokenResponse,
    summary="Seller login",
    description="Authenticates a seller. Validates that the account has the 'seller' role.",
)
@limiter.limit(AUTH_LIMIT)
async def seller_login(
    request: Request,
    response: Response,
    payload: LoginRequest = Body(...),
    db: asyncpg.Connection = Depends(get_db),
):
    result = await login_user(
        db=db,
        email=payload.email,
        password=payload.password,
        required_role="seller",
        request=request,
    )
    set_auth_cookies(response, result.access_token, result.refresh_token, result.expires_in)
    return result


@router.post(
    "/seller/logout",
    response_model=MessageResponse,
    summary="Seller logout",
)
async def seller_logout(
    current_user: CurrentUser,
    request: Request,
    response: Response,
    db: DbConn,
):
    await logout_user(
        db=db,
        token=current_user["_raw_token"],
        user=current_user,
        request=request,
    )
    clear_auth_cookies(response)
    return MessageResponse(message="Logged out successfully.")
