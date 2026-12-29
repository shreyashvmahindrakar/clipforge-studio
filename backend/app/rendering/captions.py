"""Word-timed ASS captions with a restrained karaoke highlight."""
import math
from pathlib import Path

from app.database.models import TranscriptSegment
from app.editing.edl import EditPlan


def captionable_transcript(transcript: list[TranscriptSegment],
                           plan: EditPlan | None = None) -> list[TranscriptSegment]:
    """Do not burn speech text when the local recognizer itself has weak evidence."""
    corrected = {item.segment_id for item in plan.caption_overrides} if plan else set()
    return [item for item in transcript if item.id in corrected
            or item.confidence is None or item.confidence >= 0.55]


def _ass_time(seconds: float) -> str:
    centiseconds = max(0, round(seconds * 100))
    hours, remainder = divmod(centiseconds, 360000)
    minutes, remainder = divmod(remainder, 6000)
    whole, hundredths = divmod(remainder, 100)
    return f"{hours}:{minutes:02d}:{whole:02d}.{hundredths:02d}"


def _safe_text(value: str) -> str:
    return value.replace("\\", "/").replace("{", "(").replace("}", ")").replace("\r", " ").replace("\n", " ").strip()


def _word_groups(transcript: list[TranscriptSegment], start: float, end: float,
                 max_lines: int, corrections: dict[str, str]) -> list[list[tuple[float, float, str]]]:
    words: list[tuple[float, float, str]] = []
    for sentence in transcript:
        if sentence.id in corrections:
            if start <= sentence.start_seconds < sentence.end_seconds <= end:
                labels = _safe_text(corrections[sentence.id]).split()
                step = (sentence.end_seconds - sentence.start_seconds) / len(labels)
                for index, label in enumerate(labels):
                    first = sentence.start_seconds + index * step
                    words.append((first - start, first + step - start, label))
            continue
        for item in sentence.words or []:
            first, last = float(item.get("start", -1)), float(item.get("end", -1))
            label = _safe_text(str(item.get("text", "")))
            if label and math.isfinite(first) and math.isfinite(last) and start <= first < last <= end:
                words.append((first - start, last - start, label))
        if not sentence.words and sentence.text.strip() and start <= sentence.start_seconds < sentence.end_seconds <= end:
            words.append((sentence.start_seconds - start, sentence.end_seconds - start, _safe_text(sentence.text)))
    words.sort(key=lambda item: item[0])
    groups: list[list[tuple[float, float, str]]] = []
    max_words = {1: 4, 2: 7, 3: 10}[max_lines]
    max_chars = {1: 28, 2: 46, 3: 66}[max_lines]
    for word in words:
        if not groups or not groups[-1] or len(groups[-1]) >= max_words or sum(len(item[2]) + 1 for item in groups[-1]) + len(word[2]) > max_chars \
                or word[0] - groups[-1][-1][1] > 0.7:
            groups.append([word])
        else:
            groups[-1].append(word)
        if word[2].endswith((".", "!", "?")):
            groups.append([])
    return [group for group in groups if group]


def _caption_position(plan: EditPlan, relative_at: float) -> str:
    cut = next((item for item in plan.video_segments
                if item.start <= relative_at < item.end), plan.video_segments[-1])
    if cut.mode == "gameplay_with_facecam":
        return "lower_safe_area"
    if cut.mode in {"vertical_split", "reaction_strip"}:
        return "upper_safe_area"
    return plan.caption_style.position


def write_captions(path: Path, plan: EditPlan, transcript: list[TranscriptSegment]) -> bool:
    corrections = {item.segment_id: item.text for item in plan.caption_overrides}
    groups = _word_groups(transcript, plan.source_range.start, plan.source_range.end,
                          plan.caption_style.max_lines, corrections)
    if not groups:
        return False
    position = plan.caption_style.position
    alignment = 8 if position == "upper_safe_area" else 2
    margin = 190 if alignment == 8 else 210
    header = [
        "[Script Info]", "ScriptType: v4.00+", "PlayResX: 1080", "PlayResY: 1920", "WrapStyle: 2", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: ClipForge,Arial,{plan.caption_style.font_size},&H0000D7FF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,3,0,{alignment},80,80,{margin},1",
        "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    positioned: list[tuple[list[tuple[float, float, str]], str]] = []
    for group in groups:
        current: list[tuple[float, float, str]] = []
        current_position = ""
        for word in group:
            word_position = _caption_position(plan, (word[0] + word[1]) / 2)
            if current and word_position != current_position:
                positioned.append((current, current_position))
                current = []
            current.append(word)
            current_position = word_position
        if current:
            positioned.append((current, current_position))
    for group, group_position in positioned:
        text = []
        words_per_line = max(1, math.ceil(len(group) / plan.caption_style.max_lines))
        for index, (first, last, label) in enumerate(group):
            next_start = group[index + 1][0] if index + 1 < len(group) else last
            length = max(1, round((max(last, next_start) - first) * 100))
            if index and index % words_per_line == 0:
                text.append(r"\N")
            elif index:
                text.append(" ")
            text.append(r"{\k" + str(length) + "}" + label)
        caption_start = group[0][0]
        caption_end = min(plan.source_range.end - plan.source_range.start, group[-1][1] + 0.2)
        safe_override = r"{\an8\pos(540,190)}" if group_position == "upper_safe_area" else r"{\an2\pos(540,1710)}"
        header.append(f"Dialogue: 0,{_ass_time(caption_start)},{_ass_time(caption_end)},ClipForge,,0,0,0,,{safe_override}{''.join(text)}")
    pending = path.with_suffix(".part.ass")
    pending.write_text("\n".join(header) + "\n", encoding="utf-8")
    pending.replace(path)
    return True
