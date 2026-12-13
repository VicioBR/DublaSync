"""Conferência da faixa montada e relatório das duas réguas de tempo."""
import json
import math
import subprocess
from fractions import Fraction

from utils import ffmpeg_tools
from utils.process_control import run_cancellable
from utils.segmented_localization import LocalAudio, match
from utils.segmented_texts import tr


def mkvmerge_audio_trim(path, offset, expected_duration, unit_seconds, cancel_cb=None):
    """Reconcilia a montagem com o primeiro bloco que o atraso negativo deixa no MKV."""
    result = run_cancellable(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-read_intervals", "%+#1",
         "-show_entries", "stream=start_time,time_base:packet=duration_time", "-of", "json", path],
        capture_output=True, check=True, timeout=30, cancel_check=cancel_cb,
        creationflags=ffmpeg_tools._creationflags())
    message = tr("seam_validation_mux_trim")
    try:
        data = json.loads(result.stdout)
        stream = data["streams"][0]
        first = float(stream["start_time"])
        tick = float(Fraction(stream["time_base"]))
        packet = data["packets"][0]
        frame = float(packet["duration_time"]) if packet.get("duration_time") not in (None, "N/A") else 0.
    except (KeyError, IndexError, TypeError, ValueError, ZeroDivisionError) as error:
        raise ValueError(message) from error

    # O MKV pode juntar várias amostras PCM em um bloco. A sobra precisa
    # caber em um bloco, à precisão da linha de tempo do contêiner.
    discarded = first - offset
    if (not all(math.isfinite(value) for value in (first, tick, frame))
            or tick <= 0. or frame < 0.
            or not 0. <= first < max(unit_seconds, frame) + tick
            or not 0. < discarded < expected_duration):
        raise ValueError(message)
    return {"offset_seconds": offset, "first_audio_time": first, "discarded_seconds": discarded}


def validate_decode(path, expected_duration, unit_seconds, cancel_cb=None):
    result = run_cancellable(
        ["ffmpeg","-nostdin","-v","error","-xerror","-err_detect","explode",
         "-i",path,"-map","0:a:0","-ac","1","-ar","4000","-f","f32le","-"],
        capture_output=True,check=True,cancel_check=cancel_cb,
        creationflags=ffmpeg_tools._creationflags())
    if not result.stdout or len(result.stdout)%4:
        raise ValueError(tr("seam_validation_decode"))
    duration = len(result.stdout)/16000
    error = duration-expected_duration
    # Uma unidade permite priming/padding do contêiner. Não se usa porcentagem
    # da duração do filme como tolerância de uma emenda em milissegundos.
    tolerance = max(.001,unit_seconds*1.05)
    if abs(error)>tolerance:
        raise ValueError(tr("seam_validation_duration").format(error=f"{error*1000:.3f}"))
    return {"decoded_duration":duration,"expected_duration":expected_duration,
            "duration_error_ms":error*1000,"duration_tolerance_ms":tolerance*1000,
            "full_decode":True}


def measure_output(reference, ref_idx, ref_start, audio, edits, duration,
                   expected_level, cancel_cb=None):
    loader = LocalAudio(reference,ref_idx,ref_start,audio,0,0.,cancel_cb)
    windows = [(max(0.,t-1.5),"sample") for t in (duration*.1,duration*.5,duration*.9)]
    for e in edits:
        windows += [(e["output_start"]-3.5,"before"),(e["output_end"]+.5,"after")]
    measurements = []
    for start,kind in windows:
        if cancel_cb and cancel_cb():
            raise InterruptedError()
        if start<0 or start+2.>duration or start+expected_level-.4<0:
            continue
        row={"output_time":start,"position":kind,"residual_ms":None}
        try:
            r=loader("ref",start+expected_level-.4,start+expected_level+2.4)
            d=loader("dub",start,start+2.1)
            readings=[]
            for pair in (("mix","mix"),("front","mix")):
                if pair[0] not in r.channels:
                    continue
                value=match(r,d,pair,start,2.,expected_level,.3)
                if value and value["score"]>=.25:
                    readings.append(value)
            if readings:
                best=max(readings,key=lambda v:v["score"])
                if all(abs(v["level"]-best["level"])<=.04 for v in readings):
                    row.update(residual_ms=(best["level"]-expected_level)*1000,
                               correlation=best["score"])
        except InterruptedError:
            raise
        except (ValueError,OSError,RuntimeError,subprocess.SubprocessError) as error:
            row["reason"]=type(error).__name__
        measurements.append(row)
    return measurements


def map_rulers(info, mux_offset, dub_origin, ref_origin, segments):
    report={"schema":1,"mode":"copy_with_encoded_fill","edits":[],"breaks":[],
            "copied_verified":info.get("copied_verified",False),
            "rounding_error_ms":info.get("erro_ms"),"unit_ms":info.get("quadro_ms")}
    for row in info.get("edits",[]):
        e=dict(row)
        e.update(dub_start=e["source_start"]+dub_origin,dub_end=e["source_end"]+dub_origin,
                 video_start=e["output_start"]+mux_offset,video_end=e["output_end"]+mux_offset)
        # O caminho temporário é removido ao final. Registra a estratégia usada.
        e["fill"]="ambience" if e.pop("fill_source",None) else "silence" if e["applied_delta"]>0 else None
        report["edits"].append(e)
    for segment in segments:
        loc=segment.get("localizacao")
        if loc:
            row=dict(loc)
            if loc.get("accepted"):
                row.update(dub_time=loc["dub_time"]+dub_origin,dub_end=loc["dub_end"]+dub_origin,
                           video_before=loc["video_before"]+ref_origin,
                           video_after=loc["video_after"]+ref_origin,
                           interval=[t+dub_origin for t in loc["interval"]])
            report["breaks"].append(row)
    return report


def assess_alignment(report):
    """Separa integridade da montagem de evidência de alinhamento sonoro."""
    checks = report.get("alignment", [])
    tolerance = float(report.get("unit_ms") or 0.)
    valid = [r for r in checks if r.get("residual_ms") is not None]
    outside = [r for r in valid if abs(r["residual_ms"]) > tolerance]
    report["alignment_status"] = {
        "status": "review" if outside or len(valid) < len(checks) or not valid else "measured_within_unit",
        "unit_ms": tolerance, "measured_windows": len(valid), "total_windows": len(checks),
        "outside_unit": len(outside),
        "scope": "sampled_windows_only",
    }
    return report["alignment_status"]


def _time(t):
    sign="-" if t<0 else ""
    total=round(abs(t)*1000)
    h,rem=divmod(total,3600000);m,rem=divmod(rem,60000);s,ms=divmod(rem,1000)
    return f"{sign}{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def describe_report(report):
    lines=[tr("seam_report_title")]
    trim = report.get("mux_trim")
    if trim:
        lines.append(tr("seam_report_trim").format(
            discarded=_time(trim["discarded_seconds"]), first=_time(trim["first_audio_time"])))
    decode = report.get("decode")
    if decode:
        lines.append(tr("seam_report_decode").format(
            actual=_time(decode["decoded_duration"]), expected=_time(decode["expected_duration"]),
            error=f'{decode["duration_error_ms"]:.3f}'))
    for n,e in enumerate(report["edits"],1):
        lines.append(tr("seam_report_edit").format(n=n,v0=_time(e["video_start"]),v1=_time(e["video_end"]),
                     d0=_time(e["dub_start"]),d1=_time(e["dub_end"]),error=f'{e["cumulative_error_ms"]:.3f}'))
    for b in report["breaks"]:
        if b.get("accepted"):
            lines.append(tr("seam_report_break").format(d=_time(b["dub_time"]),
                         v0=_time(b["video_before"]),v1=_time(b["video_after"])))
    checks=report.get("alignment",[])
    valid=[abs(c["residual_ms"]) for c in checks if c.get("residual_ms") is not None]
    lines.append(tr("seam_report_validation").format(n=len(valid),total=len(checks),
                 error=f"{max(valid):.3f}" if valid else "-"))
    status=report.get("alignment_status", {})
    if status.get("status") == "review":
        lines.append(tr("seam_report_review").format(
            n=status["outside_unit"]+status["total_windows"]-status["measured_windows"],
            unit=f'{status["unit_ms"]:.3f}'))
    return "\n".join(lines)


def describe_localization(segment):
    loc=segment.get("localizacao",{})
    if not loc.get("accepted"):
        if loc.get("reason") == "contradicted_alignment":
            return tr("seam_location_contradicted")
        return tr("seam_location_approximate")
    origin_d=segment.get("inicio_dub",0.)
    origin_v=segment.get("inicio_ref",0.)
    return tr("seam_location_detail").format(
        d=_time(loc["dub_time"]+origin_d),d1=_time(loc["dub_end"]+origin_d),
        v=_time(loc["video_before"]+origin_v),v1=_time(loc["video_after"]+origin_v),
        lo=_time(loc["interval"][0]+origin_d),hi=_time(loc["interval"][1]+origin_d))
