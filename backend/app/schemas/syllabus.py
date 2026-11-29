from pydantic import BaseModel, ConfigDict
from typing import List, Optional, Dict, Any
from datetime import datetime
from enum import Enum

class SyllabusStatus(str, Enum):
    PROCESSING = "PROCESSING"
    WAITING_FOR_CONFIRMATION = "WAITING_FOR_CONFIRMATION"
    CONFIRMED = "CONFIRMED"
    FAILED = "FAILED"

class Subject(BaseModel):
    name: str
    topics: List[str]

class ParsedContent(BaseModel):
    model_config = ConfigDict(extra="ignore")

    syllabus_id: Optional[str] = None
    subjects: List[Subject]
    total_subjects: Optional[int] = None
    total_topics: Optional[int] = None
    extraction_metadata: Optional[Dict[str, Any]] = None

class SyllabusResponse(BaseModel):
    id: str
    status: SyllabusStatus
    parsed_content: Optional[dict] = None  # Return as dict or ParsedContent
    error_message: Optional[str] = None
    file_name: Optional[str] = None
    file_type: Optional[str] = None
    version: Optional[int] = None

class SyllabusStatusResponse(BaseModel):
    id: str
    status: SyllabusStatus
    error_message: Optional[str] = None

class SyllabusUpdate(BaseModel):
    parsed_content: ParsedContent

class SyllabusReuploadUrlRequest(BaseModel):
    file_url: str
    file_name: Optional[str] = None

class SyllabusListItem(BaseModel):
    id: str
    file_name: Optional[str] = None
    file_type: Optional[str] = None
    status: SyllabusStatus
    error_message: Optional[str] = None
    version: int = 1
    created_at: Optional[datetime] = None

class SyllabusListResponse(BaseModel):
    syllabi: List[SyllabusListItem]
