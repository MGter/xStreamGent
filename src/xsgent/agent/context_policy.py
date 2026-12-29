"""Compatibility import for the pure context policy shared with configuration."""

from xsgent.context_policy import DEFAULT_MAX_KEEP_RECENT_PCT as DEFAULT_MAX_KEEP_RECENT_PCT
from xsgent.context_policy import (
    DEFAULT_NEW_MODEL_CONTEXT_TOKENS as DEFAULT_NEW_MODEL_CONTEXT_TOKENS,
)
from xsgent.context_policy import LEGACY_DEFAULT_CONTEXT_TOKENS as LEGACY_DEFAULT_CONTEXT_TOKENS
from xsgent.context_policy import MIN_EFFECTIVE_WINDOW_TOKENS as MIN_EFFECTIVE_WINDOW_TOKENS
from xsgent.context_policy import MIN_HYSTERESIS_GAP_TOKENS as MIN_HYSTERESIS_GAP_TOKENS
from xsgent.context_policy import CalibratedEstimate as CalibratedEstimate
from xsgent.context_policy import ContextPolicyError as ContextPolicyError
from xsgent.context_policy import ContextRatioProfile as ContextRatioProfile
from xsgent.context_policy import ResolvedContextBudget as ResolvedContextBudget
from xsgent.context_policy import (
    calibrate_schema_and_prompt_tokens as calibrate_schema_and_prompt_tokens,
)
from xsgent.context_policy import (
    resolve_proportional_context_budget as resolve_proportional_context_budget,
)
from xsgent.context_policy import validate_ratio_profile as validate_ratio_profile
