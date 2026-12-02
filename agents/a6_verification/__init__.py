"""Agent A6: Verification (B6).

Independent read path, settle time and observation window, final status
rules, and an LLM summary that cannot change the status.
"""

from agents.a6_verification.checks import DEFAULT_CHECKS, NO_VERIFICATION_NEEDED, VerificationCheck
from agents.a6_verification.final_status import NEXT_ACTIONS, decide_final_status
from agents.a6_verification.summary import RunSummarizer, RunSummary, chat_model_generator
from agents.a6_verification.verifier import StepVerifier

__all__ = [
    "DEFAULT_CHECKS",
    "NO_VERIFICATION_NEEDED",
    "VerificationCheck",
    "NEXT_ACTIONS",
    "decide_final_status",
    "RunSummarizer",
    "RunSummary",
    "chat_model_generator",
    "StepVerifier",
]
