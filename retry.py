"""Oracle Cloud A1(ARM) 무료 인스턴스 생성 재시도 (GitHub Actions용).

- 자격 증명은 워크플로가 Secrets로 ~/.oci/config 에 만듭니다. 이 파일에는 비밀값이 없습니다.
- 공개 저장소이므로 로그에는 시각·사양·결과 코드만 남기고, IP·OCID·오류 원문은 남기지 않습니다.
- 이미 같은 이름의 인스턴스가 있으면 바로 끝냅니다(시작 시 1회, 네트워크 오류 뒤에만 재확인. 429 방지로 매 회차 조회는 하지 않음).
- 성공하면 알림 메일을 받도록 일부러 종료 코드 1로 끝냅니다(로그에 SUCCESS 표시).
"""
from __future__ import annotations

import os
import random
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

import oci

NAME = "claude-writer-host"
VCN_NAME = "claude-writer-vcn"
SUBNET_NAME = "claude-writer-public-subnet"
SHAPE = "VM.Standard.A1.Flex"
SIZES = [(2, 12), (1, 6)]
BOOT_GB = 50
VPUS = 10
SSH_PUB_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ssh_public_key.pub")
BUDGET = timedelta(minutes=int(os.environ.get("RETRY_MINUTES", "330")))
KST = timezone(timedelta(hours=9))


def log(msg: str) -> None:
    print(f"{datetime.now(KST).strftime('%m-%d %H:%M:%S')} KST {msg}", flush=True)


def existing_instance(compute, comp):
    """같은 이름의 살아 있는 인스턴스를 반환(없으면 None). API 호출 수를 줄이려고 필요할 때만 부른다."""
    found = [i for i in compute.list_instances(comp, display_name=NAME).data
             if i.lifecycle_state not in ("TERMINATED", "TERMINATING")]
    return found[0] if found else None


def main() -> int:
    cfg = oci.config.from_file()
    oci.config.validate_config(cfg)
    comp = cfg["tenancy"]
    no_retry = oci.retry.NoneRetryStrategy()
    compute = oci.core.ComputeClient(cfg, retry_strategy=no_retry)
    vn = oci.core.VirtualNetworkClient(cfg)
    ident = oci.identity.IdentityClient(cfg)

    ad = ident.list_availability_domains(comp).data[0].name
    imgs = oci.pagination.list_call_get_all_results(
        compute.list_images, comp, operating_system="Canonical Ubuntu",
        operating_system_version="24.04", shape=SHAPE, sort_by="TIMECREATED", sort_order="DESC").data
    imgs = [i for i in imgs if "minimal" not in i.display_name.lower() and "aarch64" in i.display_name.lower()]
    vcns = [v for v in vn.list_vcns(comp, display_name=VCN_NAME).data if v.lifecycle_state == "AVAILABLE"]
    subs = [s for s in vn.list_subnets(comp, vcn_id=vcns[0].id, display_name=SUBNET_NAME).data
            if s.lifecycle_state == "AVAILABLE"] if vcns else []
    if not imgs or not subs:
        log("준비 실패: 이미지 또는 서브넷을 찾지 못했습니다")
        return 2
    image, subnet = imgs[0], subs[0]
    with open(SSH_PUB_FILE, encoding="utf-8") as f:
        pub = f.read().strip()
    log(f"시작: image={image.display_name}")

    found = existing_instance(compute, comp)
    if found:
        log(f"SUCCESS: {NAME} 존재({found.lifecycle_state}). 이 워크플로를 꺼도 됩니다.")
        return 1

    deadline = datetime.now(timezone.utc) + BUDGET
    attempt = 0
    while datetime.now(timezone.utc) < deadline:
        ocpus, mem = SIZES[attempt % len(SIZES)]
        attempt += 1
        details = oci.core.models.LaunchInstanceDetails(
            availability_domain=ad, compartment_id=comp, display_name=NAME, shape=SHAPE,
            shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=ocpus, memory_in_gbs=mem),
            source_details=oci.core.models.InstanceSourceViaImageDetails(
                image_id=image.id, boot_volume_size_in_gbs=BOOT_GB, boot_volume_vpus_per_gb=VPUS),
            create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=subnet.id, assign_public_ip=True),
            metadata={"ssh_authorized_keys": pub},
            is_pv_encryption_in_transit_enabled=True,
        )
        try:
            compute.launch_instance(details, opc_retry_token=uuid.uuid4().hex)
            log(f"#{attempt} {ocpus}/{mem}GB SUCCESS: 생성 요청 수락")
            return 1
        except oci.exceptions.ServiceError as e:
            if e.status in (500, 503) and "capacity" in (e.message or "").lower():
                log(f"#{attempt} {ocpus}/{mem}GB out of capacity")
            elif e.status == 429:
                log(f"#{attempt} 429 too many requests - 5분 대기")
                time.sleep(300)
                continue
            elif e.status == 401:
                log(f"#{attempt} 401 인증 실패 - 종료(Secrets 확인)")
                return 3
            else:
                log(f"#{attempt} 중단: status={e.status} code={e.code}")
                return 4
        except Exception as e:  # 네트워크 일시 오류
            log(f"#{attempt} 일시 오류 {type(e).__name__}")
            # 응답을 못 받았어도 요청이 접수됐을 수 있으니 이때만 존재 여부를 확인한다.
            try:
                found = existing_instance(compute, comp)
            except Exception:
                found = None
            if found:
                log(f"SUCCESS: {NAME} 존재({found.lifecycle_state}). 이 워크플로를 꺼도 됩니다.")
                return 1
        time.sleep(180 + random.randint(-30, 30))
    log("시간 예산 소진 - 다음 예약 실행에서 이어서 시도")
    return 0


if __name__ == "__main__":
    sys.exit(main())
