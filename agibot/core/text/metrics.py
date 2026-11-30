"""文本相似度度量：编辑距离与字/词错误率（CER/WER）。

放在 `common/` 是因为它**与任何任务无关**——比对「模型听到的」和「剧本写的」是原子级
内容保真校验（上游源仓库文档、未随导出带入）在用，但同一个
度量在翻译评测、ASR 抽检里都是同一件事。纯函数、不碰网络、不读配置。

**归一化是这套度量里最容易出错的一环，所以它是显式的**：`normalize_for_cer` 做的取舍在
中文合成语音这个场景下逐条有理由，而不是抄一份通用清单：

- **标点全去**：剧本写「就是这套力控夹爪，售后质保怎么算的」，识别结果可能一个逗号都没有，
  也可能断成三个句号。标点算进 CER 会让「一字不差但断句不同」得到一个很大的错误率，而那
  恰恰是**合成语音最正常的样子**——TTS 不读标点，ASR 是按停顿猜标点。
- **空白全去（不是折叠成一个空格）**：中文没有词边界，识别结果里的空格是模型自己插的。
  折叠成单空格会让「力控 夹爪」比「力控夹爪」多算一处错误。**代价是英文会被粘连**，所以
  英文按词算 WER 时走的是另一条路（`word_error_rate` 在归一化前先切词）。
- **大小写与全半角统一**：`NFKC` 顺手把「Ａ」折成「A」、「１」折成「1」。数字与英文缩写
  在展会话术里很常见（「三年质保」vs「3 年质保」不归一化就是两处错，但那是**读法差异不是
  识别错误**——这一条归一化处理不了，见下）。

**处理不了、必须由阈值兜的那一类差异**：

- **同音字**。R1 探针里「夹爪」被识别成「假爪」——链路无误、发音无误，纯粹是 ASR 在没有
  上下文时选错了字。中文 ASR 在合成语音上这类错误有多少，只能实测（这正是 WP-W 必须先量
  分布再定阈值的原因）。

**曾经也想留给阈值、但实测证明阈值兜不住的那一类**：数字与符号的读法。这份文档原先写着
「归一化中文数字需要一份映射表和分词，收益不确定而误伤风险实在（「一下」里的「一」不该变成
「1」），因此**不做**，留给阈值」。2026-09-03 的 M2 验收实跑把这个赌注判负了——46 条真实
cue 里 5 条（10.9%）落在这一类，**3 条判不通过、2 条以 0.007 和 0.039 的余量侥幸过线**：

```
ref ±0.02 → 归一化 002      hyp 正负零点零二     d=6  cer 0.222  FAIL
ref ±0.02 → 归一化 002      hyp 正负零点零二毫米  d=7  cer 0.259  FAIL
ref 零点零二 → 零点零二      hyp 0.02            d=4  cer 0.333  FAIL   ← 方向相反
ref ±0.05 → 归一化 005      hyp 正负零点零五     d=6  cer 0.111  过线余量 0.039
ref ip65  → ip65           hyp ip六五           d=4  cer 0.143  过线余量 0.007
```

三件事让原来的判断站不住：①`_DROPPED_CATEGORIES` 把 `±` 当符号**整个删掉**，于是参考侧
连「正负」这个音都不剩，而识别侧老老实实写着它——归一化自己在**制造**单边差异；②TTS 把
`±0.02` 读成「正负零点零二」是**完全正确的行为**，判它不保真是判错了；③方向**不固定**，
ASR 时而写数字（`ip六五`→ 不，是 ref `ip65` / hyp `ip六五`）时而写汉字，任何单向规则都只
能对一半。而阈值兜不住的原因是结构性的：一个 `±0.02` token 在一句 27 字的话里就是 6~7 处
编辑距离，比值必然过线，长句靠句子够长侥幸压住、短句必挂。

因此现在**做**这件事，但只做**保值的一半**：`spoken_form` 把数字与 `±` 折成中文读法
（`0`→`零`、数字间的 `.`→`点`、`±`→`正负`），**只朝这一个方向**。原来那条误伤担忧恰恰
指向反方向——把中文数字折成阿拉伯数字才会把「等一下」变成「等一1」，而这批语料里真的有
「等一下」这条 cue。朝汉字折没有这个歧义：`0`~`9` 只有一个读法。

**读法归一化必须成对做**（`normalize_pair_for_cer`），不能塞进 `normalize_for_cer` 各
自调用：要不要折读法取决于**这一对**里有没有中文（拉丁文本读 `0.02` 是 "zero point zero
two"，折成汉字是错的），逐边判断会出现「参考侧折了、识别侧没折」这种自己造出来的差异。

**这一条归一化处理不了的残余**（继续留给阈值，记在这里以便复盘）：`%` 的读法要把「百分之」
挪到数字**前面**，是重排不是替换，做错反而加编辑距离，因此不碰；多位数的分组读法
（`65`→「六十五」而不是逐位「六五」、`2026`→「两千零二十六」）逐位折只能对上「六五」这种
码号式读法，量词式读法会剩下一两个 `十`/`百` 的零头——但那个零头正是 `min_edit_distance`
与阈值该管的尺度，比今天整个 token 对不上要好。
"""

import unicodedata

# 归一化时丢掉的 Unicode 大类：标点（P*）、符号（S*）、分隔（Z*）、控制与格式（C*）。
# 按大类而不是列一张标点表：中英文标点加起来是个长尾（「，。、；：！？…—「」『』（）"'`~」
# 还有全角空格），列表总会漏，而「凡是标点符号都不算内容」这条判据本身是清楚的
_DROPPED_CATEGORIES = ("P", "S", "Z", "C")

# 数字的中文读法，**逐位**。不做分组（见模块文档末尾的残余说明）
_DIGIT_READINGS = {
    "0": "零",
    "1": "一",
    "2": "二",
    "3": "三",
    "4": "四",
    "5": "五",
    "6": "六",
    "7": "七",
    "8": "八",
    "9": "九",
}

# 会被 `_DROPPED_CATEGORIES` 删掉、但 TTS 一定会读出来的符号。**删掉它等于制造单边差异**
# ——参考侧的 `±` 没了，识别侧的「正负」还在。这张表只收「读法唯一、且不需要重排」的符号：
# `%` 要把「百分之」挪到数字前面，是重排，不收
_SYMBOL_READINGS = {"±": "正负"}


def spoken_form(text):
    """把数字与符号折成中文读法：`±0.02` → `正负零点零二`。

    **只朝「数字→汉字」这一个方向**，因为反方向有歧义（「等一下」里的「一」不是数字），
    见模块文档。数字间的 `.` 读「点」，句末的 `.` 不是——所以要看左右两边，不能无条件替换。
    """
    normalized = unicodedata.normalize("NFKC", str(text or ""))
    read = []
    for index, char in enumerate(normalized):
        if char in _DIGIT_READINGS:
            read.append(_DIGIT_READINGS[char])
        elif char in _SYMBOL_READINGS:
            read.append(_SYMBOL_READINGS[char])
        elif char == "." and _is_between_digits(normalized, index):
            read.append("点")
        else:
            read.append(char)
    return "".join(read)


def _is_between_digits(text, index):
    return (
        index > 0
        and text[index - 1] in _DIGIT_READINGS
        and index + 1 < len(text)
        and text[index + 1] in _DIGIT_READINGS
    )


def normalize_pair_for_cer(reference, hypothesis):
    """成对归一化，返回 `(ref, hyp)`：先按这一对的语言决定要不要折读法，再逐边归一化。

    **成对而不是逐边**是这个函数存在的全部理由。折读法只在中文下成立，而判断依据必须取自
    两边的并集：参考侧写着「零点零二」、识别侧写着「0.02」时，只看识别侧会判成「非中文」
    从而不折，于是自己造出一处 4 字差异。取并集则两边都折成「零点零二」，差异归零。
    """
    if contains_cjk(reference) or contains_cjk(hypothesis):
        reference, hypothesis = spoken_form(reference), spoken_form(hypothesis)
    return normalize_for_cer(reference), normalize_for_cer(hypothesis)



def normalize_for_cer(text):
    """CER 比对前的归一化：NFKC + 去标点/符号/空白 + 转小写。

    见模块文档：标点与空白**全部去掉**而不是折叠，因为 TTS 不读标点、ASR 自己猜标点，
    把它们算进错误率会让「一字不差只是断句不同」拿到一个很难看的数字。
    """
    if not text:
        return ""
    normalized = unicodedata.normalize("NFKC", str(text))
    kept = [
        char
        for char in normalized
        if unicodedata.category(char)[0] not in _DROPPED_CATEGORIES
    ]
    return "".join(kept).lower()


def edit_distance(reference, hypothesis):
    """Levenshtein 距离（增/删/替各计 1）。参数可以是字符串，也可以是词列表。

    滚动两行而不是开满整张表：一条 cue 的文本只有几十字，省的不是内存而是**读的人的注意力**
    ——两行的写法一眼能看出它就是标准 DP，开二维表还得再确认一遍边界。
    """
    reference, hypothesis = list(reference), list(hypothesis)
    if not reference:
        return len(hypothesis)
    if not hypothesis:
        return len(reference)

    previous = list(range(len(hypothesis) + 1))
    for row, ref_item in enumerate(reference, start=1):
        current = [row]
        for column, hyp_item in enumerate(hypothesis, start=1):
            cost = 0 if ref_item == hyp_item else 1
            current.append(
                min(
                    previous[column] + 1,  # 删
                    current[column - 1] + 1,  # 增
                    previous[column - 1] + cost,  # 替/留
                )
            )
        previous = current
    return previous[-1]


def character_error_rate(reference, hypothesis):
    """归一化后按**字**算的错误率：编辑距离 / 参考文本长度。

    参考文本归一化后为空时返回 0.0 而不是抛错也不是 1.0：这种情况是「剧本这条 cue 只有标点」
    ——它是剧本的问题，不是渲染的问题，在这里判成「内容不保真」会把账记到错的那一侧
    （落盘前的 `validate_script` 才是该拦它的地方）。

    **可以大于 1.0**：识别结果比参考长很多时（模型开始自由发挥、或者音频里混进了别的声音），
    比值会超过 1。不夹到 1.0，因为「错得比原文还长」与「全错」是两种不同的故障，夹掉就分不出。

    走 `normalize_pair_for_cer` 而不是逐边 `normalize_for_cer`：数字与 `±` 的读法要成对折，
    见模块文档。
    """
    ref, hyp = normalize_pair_for_cer(reference, hypothesis)
    if not ref:
        return 0.0
    return edit_distance(ref, hyp) / len(ref)


def word_error_rate(reference, hypothesis):
    """归一化后按**词**算的错误率，供英文/拉丁语系文本使用。

    与 CER 的区别不只是粒度：这里**先按空白切词再逐词归一化**，因为
    `normalize_for_cer` 会把空白全去掉（中文需要如此），对英文直接用会把整句粘成一个词。
    """
    ref = normalize_words_for_wer(reference)
    hyp = normalize_words_for_wer(hypothesis)
    if not ref:
        return 0.0
    return edit_distance(ref, hyp) / len(ref)


def normalize_words_for_wer(text):
    """按空白切词、逐词归一化、丢掉归一化后为空的词，返回词列表。

    单独抽出来是因为**词表不能有第二份实现**：调用方要判「这条参考够不够长」或者要算词级
    编辑距离时，如果自己写一遍 `text.split()`，算出来的词数与 `word_error_rate` 的分母就
    不是一回事——比值和距离基于两套切分，谁也对不上谁。这正是 (vvvvvv) 那一族坑的形状。
    """
    return [
        token
        for token in (normalize_for_cer(word) for word in str(text or "").split())
        if token
    ]


def uses_character_metric(reference, hypothesis, mode="auto"):
    """这一对文本该按**字**（CER）还是按**词**（WER）度量。

    `auto` 取的是**两边的并集**，与 `normalize_pair_for_cer` 判要不要折读法用的是同一个
    条件——必须是同一个，理由在那个函数的文档里已经写过一遍：判据只看参考侧时，
    「参考写 `IP65`、识别写 `IP六五`」会被判成非中文，可归一化层早已把两边都折成了
    `ip六五`（**完全一致**）。于是词级度量拿一个中文串当成 1 个词，WER = 1/1 = 1.0，
    与实际准确度毫无关系。2026-09-07 的 50 场跑批实撞到这一条（`00001/C011`），假数字
    还顺着裁决 brief 被写进了 world 记忆待审队列，详见 PROGRESS §5 的 (vvvvvv)。

    抽成公开函数而不是留在 `error_rate` 里，是因为别的判据要用**同一个**
    判断来决定「不一致处数」按字数还是按词数报——两处各写一遍必然漂。
    """
    if mode not in ("auto", "cer", "wer"):
        raise ValueError("mode 只能是 auto / cer / wer，收到 {!r}".format(mode))
    if mode == "cer":
        return True
    if mode == "wer":
        return False
    return contains_cjk(reference) or contains_cjk(hypothesis)


def error_rate(reference, hypothesis, mode="auto"):
    """按语言选度量：中文按字（CER），拉丁文按词（WER）。

    `mode="auto"` 时**从文本内容判定而不是从文件名或配置**（原则 7）：参考或识别任一侧
    出现 CJK 字符就按字算（并集的理由见 `uses_character_metric`）。混排
    （「力控夹爪 SKU-3 的质保」）按字算——那种句子里的英文片段只占少数，按词切会把一整句
    中文当成一个词。
    """
    return (
        character_error_rate(reference, hypothesis)
        if uses_character_metric(reference, hypothesis, mode)
        else word_error_rate(reference, hypothesis)
    )


def contains_cjk(text):
    """文本里有没有 CJK 表意字符。用于 `error_rate` 的 auto 分流。"""
    for char in str(text or ""):
        if unicodedata.name(char, "").startswith("CJK UNIFIED IDEOGRAPH"):
            return True
    return False
