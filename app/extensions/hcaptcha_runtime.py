# -*- coding: utf-8 -*-
import asyncio

from hcaptcha_challenger.agent import AgentV
from hcaptcha_challenger.models import ChallengeSignal
from loguru import logger


async def wait_for_challenge_signal(
    agent: AgentV, *, context: str, timeout_seconds: float
) -> ChallengeSignal:
    try:
        signal = await asyncio.wait_for(agent.wait_for_challenge(), timeout=timeout_seconds)
    except Exception as err:
        reason = type(err).__name__
        if str(err) == "hCaptcha challenge frame unavailable":
            reason = "challenge frame unavailable"
        logger.warning(
            "hCaptcha challenge wait failed | context={} | timeout={}s | error={}",
            context,
            timeout_seconds,
            reason,
        )
        raise

    logger.info(
        "hCaptcha component result | context={} | signal={} | Epic outcome unverified",
        context,
        signal.value,
    )
    return signal
