"""
AstrBot 万象画卷插件 v3.0 - 单一人设 Prompt 构造服务
"""
import os
import re
from typing import Tuple, Dict, Any
from astrbot.api import logger
from ..models import PluginConfig

_CHIBI_FILENAME_RE = re.compile(r"(^|[-_.])q\d*$")


def is_chibi_ref_path(path: Any) -> bool:
    stem = os.path.splitext(os.path.basename(str(path)))[0].lower()
    return "chibi" in stem or bool(_CHIBI_FILENAME_RE.search(stem))


class PersonaManager:
    def __init__(self, config: PluginConfig):
        self.config = config

    def build_persona_prompt(self, user_input_action: str, chibi: bool = False) -> Tuple[str, Dict[str, Any]]:
        action_prompt_part = user_input_action.strip() or "looking at camera and smiling"
        persona_base_part = self.config.persona_base_prompt.strip()
        if chibi:
            # 配了 Q版基础人设就整套替换，避免默认人设里的「正常比例」与 Q版打架
            _chibi_base = str(getattr(self.config, "chibi_base_prompt", "") or "").strip()
            if _chibi_base:
                persona_base_part = _chibi_base
            _chibi_extra = str(getattr(self.config, "chibi_prompt", "") or "").strip()
            action_prompt_part = (
                action_prompt_part
                + (f", {_chibi_extra}" if _chibi_extra else "")
                + ", full illustrated scene with a real environment, camera perspective and light; "
                "no plain or white backdrop, no transparent background, no character sheet, no sticker sheet, "
                "the character is placed inside the scene, not floating on a blank canvas"
            )
        if persona_base_part:
            final_prompt = f"{persona_base_part}, {action_prompt_part}"
        else:
            final_prompt = action_prompt_part

        extra_kwargs = {}
        target_img = self.config.persona_ref_image
        if chibi:
            chibi_ref_raw = str(getattr(self.config, "chibi_ref_image", "") or "").strip()
            chibi_refs = [line.strip() for line in chibi_ref_raw.splitlines() if line.strip()]
            if chibi_refs:
                target_img = chibi_refs[0]
            else:
                _imgs = list(getattr(self.config, "persona_ref_images", []) or [])
                _q_imgs = [_i for _i in _imgs if is_chibi_ref_path(_i)]
                if _q_imgs:
                    target_img = _q_imgs[0]

        if target_img:
            if target_img.startswith("http"):
                extra_kwargs["persona_ref"] = target_img
                logger.info(f"🌐 已加载网络 URL 形象参考图: {target_img}")
            elif os.path.exists(target_img):
                extra_kwargs["persona_ref"] = target_img
                logger.info(f"⚡ 已加载本地固定形象参考图: {target_img}")
            else:
                logger.warning(f"⚠️ 找不到配置的形象参考图: '{target_img}'，请在 WebUI 重新上传。")

        return final_prompt, extra_kwargs
