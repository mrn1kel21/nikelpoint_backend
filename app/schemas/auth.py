from typing import Literal
from pydantic import BaseModel, Field, EmailStr
from app.schemas.base import BaseSchema

class TokenResponse(BaseSchema):
    access_token: str
    refresh_token: str = ""
    token_type: str = "bearer"

class LoginRequest(BaseSchema):
    login: str
    password: str

class AdminLoginRequest(BaseSchema):
    username: str
    password: str

class AdminDocumentAccessRequest(BaseSchema):
    password: str

class VerifyPinRequest(BaseSchema):
    pin_code: str

class SetPinCodeRequest(BaseSchema):
    pin_code: str

class SendPinResetCodeRequest(BaseModel):
    email: EmailStr

class ResetPinCodeRequest(BaseModel):
    email: EmailStr
    code: str
    new_pin_code: str

class SendCodeRequest(BaseModel):
    email: EmailStr

class VerifyCodeRequest(BaseModel):
    email: EmailStr
    code: str

class RequestResetRequest(BaseSchema):
    phone: str

class ResetPasswordRequest(BaseSchema):
    token: str
    new_password: str

class TelegramBindRequest(BaseSchema):
    token: str
    telegram_id: str

class TelegramMobileLoginRequest(BaseModel):
    id_token: str = Field(..., description="ID Token (JWT), полученный от Telegram Native Login")

class TelegramMobileBindRequest(BaseModel):
    id_token: str = Field(..., description="ID Token (JWT), полученный от Telegram Native Login")

class MaxBindRequest(BaseSchema):
    token: str
    max_id: str

class MaxBindPhoneRequest(BaseSchema):
    phone: str
    max_id: str

class MaxAssociateRequest(BaseSchema):
    token: str
    max_id: str

class WebAuthnRegisterVerifyRequest(BaseModel):
    credential_id: str
    public_key: str

class WebAuthnLoginVerifyRequest(BaseModel):
    credential_id: str

class OAuthLoginRequest(BaseModel):
    provider: Literal["yandex", "yandex_android", "telegram", "vk", "mailru", "google"]
    uid: str | None = None
    code: str | None = None
    code_verifier: str | None = None
    state: str | None = None
    device_id: str | None = None
    email: str | None = None
    redirect_uri: str | None = None
    telegram_data: dict | None = None
    id_token: str | None = None
    access_token: str | None = None
    is_mobile: bool | None = False

class VkBindRequest(BaseModel):
    code: str | None = None
    code_verifier: str | None = None
    state: str | None = None
    device_id: str | None = None
    redirect_uri: str | None = None
    uid: str | None = None

class VkMobileBindRequest(BaseModel):
    access_token: str = Field(..., description="OAuth access_token из VK ID SDK")

class VkMobileLoginRequest(BaseModel):
    access_token: str = Field(..., description="OAuth access_token из VK ID SDK")

class YandexBindRequest(BaseModel):
    code: str | None = None
    access_token: str | None = None
    redirect_uri: str | None = None

class YandexMobileBindRequest(BaseModel):
    code: str | None = None
    access_token: str | None = Field(None, description="OAuth access_token из Yandex SDK")
    redirect_uri: str | None = None

class YandexMobileLoginRequest(BaseModel):
    code: str | None = None
    access_token: str | None = Field(None, description="OAuth access_token из Yandex SDK")
    redirect_uri: str | None = None