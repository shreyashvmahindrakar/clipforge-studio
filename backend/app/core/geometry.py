"""Normalized source-frame geometry shared by API, analysis and edit plans."""
from pydantic import BaseModel, Field, model_validator


class Region(BaseModel):
    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)
    width: float = Field(gt=0, le=1)
    height: float = Field(gt=0, le=1)

    @model_validator(mode="after")
    def within_frame(self) -> "Region":
        if self.x + self.width > 1.000001 or self.y + self.height > 1.000001:
            raise ValueError("Region extends beyond video frame")
        return self
