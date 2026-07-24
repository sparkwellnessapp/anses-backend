from pydantic import BaseModel


class CajaRotationEntry(BaseModel):
    signature_id: str
    signature_name: str
    count: int


class CajaSignPreviewResponse(BaseModel):
    file_count: int
    rotation_breakdown: list[CajaRotationEntry]
