"""Normalize bounded money and duration expressions without floating point."""
import re

_DIGITS = "零一二三四五六七八九"
_TRANSLATE = str.maketrans("〇两壹贰叁肆伍陆柒捌玖拾佰仟", "零二一二三四五六七八九十百千")
_NUM = r"[零〇一二两三四五六七八九十百千万壹贰叁肆伍陆柒捌玖拾佰仟]+"
_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000}


def _integer(raw):
    chars = raw.translate(_TRANSLATE)
    if all(c in _DIGITS for c in chars):
        return "".join(str(_DIGITS.index(c)) for c in chars)
    total, digit, last = 0, None, 100000
    for i, char in enumerate(chars):
        if char in _DIGITS:
            if digit not in (None, 0):
                return raw
            digit = _DIGITS.index(char)
        else:
            unit = _UNITS[char]
            if unit >= last or (digit is None and not (char == "十" and i == 0)):
                return raw
            total += (1 if digit is None else digit) * unit
            last, digit = unit, None
    return str(total + (digit or 0))


def normalize_plan(text):
    # Ordinals and quantifiers are not a request for a one-period plan.
    text = re.sub(r"(?:每一|每个|逐)期", "每期", text)
    text = re.sub(r"最后一(?:个)?期|最末一期", "末期", text)
    text = re.sub(r"第(?:一|1)期", "首期", text)
    text = re.sub(r"(?:每|最后)1期", lambda m: "每期" if m[0].startswith("每") else "末期", text)
    text = re.sub(r"(?:一|1)整年", "12期", text)
    text = re.sub(r"(?:一|1)个季度", "3期", text)
    text = re.sub(r"(?:两|二|2)个季度", "6期", text)
    text = re.sub(r"(?:四|4)个季度", "12期", text)
    text = re.sub(r"第(?:\d+|" + _NUM + r")期", "其中某期", text)
    text = text.replace("一次性", "整笔").replace("一次还清", "整笔还清")
    text = re.sub(r"(?<![分拆摊])一次(?!分)", "单次", text)
    text = re.sub(r"(?:一|1)年半", "18期", text)
    text = re.sub(r"半(?:个)?年(?!前|后|内)", "6期", text)
    text = re.sub(r"(?:每月|一个月)(?:一|1)期", "按月还款", text)
    text = re.sub(r"(" + _NUM + r")(?:点(" + _NUM + r"))?(?=元|块|期|个期|个月|年|分|拆|摊|次|[,，。]|$)",
                  lambda m: _integer(m[1]) + ("." + _integer(m[2]) if m[2] else ""), text)
    text = re.sub(r"(?<![\d.])(\d{1,3})年(?!前|后|内|化|利)", lambda m: str(int(m[1])*12)+"期", text)
    text = re.sub(r"(\d+)个月(?!前|后|内)", r"\1期", text)
    text = re.sub(r"(?:分成|分为|拆成|摊成|分|拆|摊)(\d+)次", r"分\1期", text)
    text = re.sub(r"(\d+)个期", r"\1期", text)
    # Explicit corrections supersede only values of the same type.
    text = re.sub(r"不是\d+期[,，]?(?:是|改成|换成)(?=\d+期)", "", text)
    text = re.sub(r"不是\d+(?:元|块)?[,，]?(?:是|改成|换成)(?=\d+(?:元|块))", "", text)
    return text
