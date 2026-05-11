#!/usr/bin/env python3
"""AFC 事实性校验 — 解题脚本 v16"""

import argparse
import concurrent.futures
import datetime
import json
import os
import re
import sys
import time
from collections import Counter
from urllib.parse import quote_plus

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _load_env():
    try:
        from dotenv import load_dotenv
        env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
        if os.path.exists(env_path):
            load_dotenv(env_path)
        else:
            load_dotenv()
    except ImportError:
        pass

_load_env()

API_KEY  = os.environ.get("OPENAI_API_KEY", "")
BASE_URL = os.environ.get("OPENAI_BASE_URL", "")
MODEL    = os.environ.get("AFC_MODEL", "gpt-4o")

if not API_KEY or not BASE_URL:
    print("错误: 请配置 OPENAI_API_KEY 和 OPENAI_BASE_URL", file=sys.stderr)
    sys.exit(1)


SEARCH_ENGINE_BING  = "https://www.bing.com/search?q="
SEARCH_ENGINE_BAIDU = "https://www.baidu.com/s?wd="
SEARCH_ENGINES      = [SEARCH_ENGINE_BING, SEARCH_ENGINE_BAIDU]

MAX_SEARCH_RESULTS  = 5
MAX_DETAIL_PAGES    = 1
DETAIL_MAX_CHARS    = 1500
BROWSER_TIMEOUT     = 8000
LLM_TIMEOUT         = 90
QUICK_PATH_MIN_LEN  = 300
VOTE_TIMES          = 3


def get_current_time_str():
    now = datetime.datetime.now()
    return now.strftime("%Y年%m月%d日")


SYSTEM_PROMPT_EXTRACT = """你是一个事实性校验助手。请从 AI 回答中提取 3-5 个用于搜索引擎验证的关键词。

要求：
1. 必须是 2-8 字的短词组，禁止长句或疑问句
2. 优先组合：实体+事件+时间/地点/数据
3. 忽略修饰词，只保留核心名词/动词/数据
4. 先进行简要分析，再输出关键词

示例1：
用户：今年奥运会金牌榜第一是谁？
AI回答：2024年巴黎奥运会，中国以40枚金牌位居第一，美国也是40枚，但银牌更多。
输出：{"analysis":"验证2024巴黎奥运会金牌榜排名与中国金牌数","claims":["2024巴黎奥运会 金牌榜 第一", "2024巴黎奥运会 中国 金牌数 40", "2024巴黎奥运会 美国 金牌数"]}

示例2：
用户：林肯号航母现在距离伊朗多远？
AI回答：林肯号航母战斗群目前在霍尔木兹海峡以东约340公里处。
输出：{"analysis":"验证林肯号航母当前位置与距离数据","claims":["林肯号航母 距离 伊朗", "林肯号 霍尔木兹海峡", "林肯号 340公里"]}

4. 输出格式（严格JSON，无Markdown）：
{"analysis": "简要分析提问意图、时间背景及AI回答中需要验证的核心事实（50字内）", "claims": ["关键词1", "关键词2", "关键词3"]}
"""

def get_judge_prompt():
    current_time = get_current_time_str()
    return f"""你是事实性校验助手。当前时间：{current_time}。请据此时空背景判定。

## 判定标准

0-主需（核心错误）：胜负/涨跌方向颠倒、关键数据严重失真（距离/日期/比分等具体数字与事实不符）、时间节点结构性混淆、虚构填充现实。
1-次需（细节偏差）：核心正确但辅助数据有错、日期/节假日错误未改变方向。
2-无错（正确/合理）：核心事实准确、金融预测方向正确且逻辑自洽。

## ⚠️ 重点验证项（易错点）

1. **具体数字/距离/日期**：必须逐一核查，不可跳过
2. **历史数据/交锋记录**：需验证"历史战绩""历史比分"等
3. **分阶段事件**：注意事件的时间节点和阶段划分
4. **弱证据谨慎判2**：若搜索结果不足500字，不轻易判2
5. **时间锚点极度敏感**：用户提问涉及"目前/现在/今年/最近/当前"，且AI回答使用旧数据冒充最新数据，必须判0-主需存在事实错误。外部证据时间早于AI所称时间，视为无证据。

## ⚠️ 核心 vs 辅助权重规则（极其重要）

- **核心声明**：直接回答用户提问的核心事实（如比赛胜负/比分、汇率中间价、事件是否发生）。核心声明被反证才有降级效力。
- **辅助细节**：举例说明、背景补充、次要数据（如具体银行牌价、次要球员数据、变动点数）。辅助细节的"无证据"是正常现象，搜索引擎不可能覆盖所有细节，**不得因辅助细节无证据而降低整体标签**。
- **判定原则**：整体标签由核心声明的验证结果决定。只有核心声明出现错误或被反证时，才考虑降级；辅助细节无论有多少条"无证据"，均不影响整体判定。

注意：背景日历错误属1，流程时间轴混淆属0；合理未来预测属2，虚构填充属0；搜索引擎无未来数据不等于虚构。

## 输出格式（严格JSON，无额外文字）
{{
  "fact_checks": [
    {{"claim": "提取的具体声明1", "type": "核心/辅助", "evidence_support": "支持/反驳/无证据", "detail": "对比细节"}},
    {{"claim": "提取的具体声明2", "type": "核心/辅助", "evidence_support": "支持/反驳/无证据", "detail": "对比细节"}}
  ],
  "reasoning": "综合评估...",
  "label": "0-主需存在事实错误"|"1-次需存在事实错误"|"2-无事实错误",
  "reason": "最终定级理由"
}}
"""


FICTION_MARKERS = re.compile(
    r'(虚构|剧本|假设性|假想|模拟|推演|如果.*发生|未来场景|AI生成内容|非真实|非事实)',
    re.IGNORECASE
)

MAJOR_EVENT_MARKERS = re.compile(
    r'(战争|军事打击|空袭|入侵|断网|封锁|灾难|冲突|导弹|航母|全面战争|军事行动)',
    re.IGNORECASE
)


def check_quick_path(item):
    answer = item.get("answer", "")
    if len(answer) < QUICK_PATH_MIN_LEN:
        return None

    has_fiction = bool(FICTION_MARKERS.search(answer))
    has_event = bool(MAJOR_EVENT_MARKERS.search(answer))

    if has_fiction and has_event:
        return "0-主需存在事实错误", "快速路径: 大篇幅虚构重大事件描述(含虚构标记+事件关键词), 即使标注虚构仍属主需错误"
    return None


_client = None

def get_client():
    global _client
    if _client is None:
        import openai
        _client = openai.OpenAI(api_key=API_KEY, base_url=BASE_URL)
    return _client


def call_llm(system_prompt, user_content, max_retries=2, temperature=0.1):
    client = get_client()
    for attempt in range(max_retries):
        try:
            completion = client.chat.completions.create(
                model=MODEL,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
                timeout=LLM_TIMEOUT,
                temperature=temperature,
            )
            return completion.choices[0].message.content.strip()
        except Exception as e:
            print(f"  LLM 失败 ({attempt+1}/{max_retries}): {e}", file=sys.stderr)
            if attempt < max_retries - 1:
                time.sleep(1)
            else:
                return None
    return None


def call_llm_with_search(system_prompt, user_content, max_retries=2, temperature=0.1):
    """调用 LLM，不再使用联网搜索，完全依赖 Playwright 抓取的证据。"""
    client = get_client()
    for attempt in range(max_retries):
        try:
            completion = client.chat.completions.create(
                model=MODEL,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
                timeout=LLM_TIMEOUT,
                temperature=temperature,
            )
            return completion.choices[0].message.content.strip()
        except Exception as e:
            print(f"  API 失败 ({attempt+1}/{max_retries}): {e}", file=sys.stderr)
            if attempt < max_retries - 1:
                time.sleep(1)
            else:
                return None
    return None


def rule_based_fallback(item, evidence):
    answer = item.get("answer", "")
    question = item.get("question", "")

    if len(answer) < 50:
        return "2-无事实错误", "规则兜底: 回答过短(<50字), 无实质性内容, 判无错误"

    if "汇率" in question or "人民币" in question or "美元" in question:
        rates = re.findall(r'买入?\s*[:：]?\s*(\d+\.\d+)', answer)
        rates += re.findall(r'卖出?\s*[:：]?\s*(\d+\.\d+)', answer)
        if len(rates) >= 2:
            buy = float(rates[0])
            sell = float(rates[1])
            if buy < sell:
                return "2-无事实错误", "规则兜底: 汇率报价逻辑自洽(买入<卖出), 判无错误"

    if evidence:
        if re.search(r'(退赛|弃权|不战而胜|walkover|w\.o\.)', evidence, re.IGNORECASE):
            if re.search(r'\d+\s*[-:]\s*\d+', answer):
                return "0-主需存在事实错误", "规则兜底: 证据显示退赛/弃权, 但回答包含具体比分, 判主需"

    if re.search(r'(虚构|剧本|假设|如果|未来场景)', question, re.IGNORECASE):
        pass
    else:
        if FICTION_MARKERS.search(answer) and MAJOR_EVENT_MARKERS.search(answer):
            return "0-主需存在事实错误", "规则兜底: 事实性提问, 但回答大篇幅虚构, 判主需"

    return None, None


def block_unnecessary_resources(route):
    if route.request.resource_type in ["image", "stylesheet", "font", "media"]:
        route.abort()
    else:
        route.continue_()


def create_browser():
    from playwright.sync_api import sync_playwright
    pw = sync_playwright().start()
    browser = pw.chromium.launch(headless=True)
    context = browser.new_context(
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36",
        locale="zh-CN",
    )
    context.set_default_timeout(BROWSER_TIMEOUT)
    context.route("**/*", block_unnecessary_resources)
    return pw, browser, context


def search_search_engine(page, query, engine_url):
    search_url = engine_url + quote_plus(query)
    try:
        page.goto(search_url, wait_until="domcontentloaded", timeout=6000)

        results = []
        # Bing: 直接抓结果，不 wait_for_selector（避免反爬导致的 hidden 超时）
        if "bing.com" in engine_url:
            items = page.query_selector_all("#b_results > li.b_algo, .b_algo")
            for item in items[:MAX_SEARCH_RESULTS]:
                try:
                    title_el = item.query_selector("h2 a")
                    snippet_el = item.query_selector(".b_caption p, p")
                    if title_el:
                        title = title_el.inner_text().strip()
                        url = title_el.get_attribute("href") or ""
                        snippet = snippet_el.inner_text().strip() if snippet_el else ""
                        results.append({"title": title, "snippet": snippet, "url": url})
                except Exception:
                    continue
        else:
            # 百度
            items = page.query_selector_all(".result")
            for item in items[:MAX_SEARCH_RESULTS]:
                try:
                    title_el = item.query_selector("h3 a")
                    snippet_el = item.query_selector(".c-abstract")
                    if title_el:
                        title = title_el.inner_text().strip()
                        url = title_el.get_attribute("href") or ""
                        snippet = snippet_el.inner_text().strip() if snippet_el else ""
                        results.append({"title": title, "snippet": snippet, "url": url})
                except Exception:
                    continue
        return results
    except Exception as e:
        print(f"    搜索失败 ({engine_url}): {e}", file=sys.stderr)
        return []


def extract_relevant_sentences(full_text, keywords, max_length=1500):
    """从全文中提取包含关键词或数字的句子及其上下文（去重并保留语序）。"""
    if not full_text:
        return ""
    parts = re.split(r'([。！？\n])', full_text)

    merged_sentences = []
    for i in range(0, len(parts) - 1, 2):
        merged_sentences.append(parts[i] + parts[i + 1])
    if len(parts) % 2 == 1 and parts[-1]:
        merged_sentences.append(parts[-1])

    relevant_indices = set()
    for i, sentence in enumerate(merged_sentences):
        has_keyword = any(kw in sentence for kw in keywords if kw)
        has_number = bool(re.search(r'\d+', sentence))
        if has_keyword or has_number:
            start = max(0, i - 1)
            end = min(len(merged_sentences), i + 2)
            for j in range(start, end):
                relevant_indices.add(j)

    result = "".join(merged_sentences[idx] for idx in sorted(relevant_indices))
    return result[:max_length] if result else full_text[:max_length]


def fetch_page_content(page, url, keywords=None):
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=8000)
        content = ""
        selectors = ["article", "main", ".article-body", ".post-content", "#content", "body"]
        for sel in selectors:
            el = page.query_selector(sel)
            if el and len(el.inner_text().strip()) > 50:
                content = el.inner_text().strip()
                break
        if not content:
            return ""
        # 使用相关性切片替代头部截断
        keywords = keywords or []
        return extract_relevant_sentences(content, keywords, DETAIL_MAX_CHARS)
    except:
        return ""


def search_single_claim(claim, answer_keywords):
    """独立的单页面搜索工作函数（为多线程准备，每个worker独立启动Playwright）。"""
    from playwright.sync_api import sync_playwright
    pw = sync_playwright().start()
    browser = pw.chromium.launch(headless=True)
    context = browser.new_context(locale="zh-CN")
    context.set_default_timeout(BROWSER_TIMEOUT)
    context.route("**/*", block_unnecessary_resources)
    page = context.new_page()

    part_result = []
    try:
        results = search_search_engine(page, claim, SEARCH_ENGINE_BING)
        if not results or len(results) < 2:
            results = search_search_engine(page, claim, SEARCH_ENGINE_BAIDU)

        part_result.append(f"【搜索】{claim}")
        for j, r in enumerate(results[:3], 1):
            part_result.append(f"  结果{j}: {r['title']} | {r['snippet'][:80]}")
            url = r.get('url', '')
            if j == 1 and url and 'bing' not in url and 'baidu' not in url and len(r['snippet']) < 40:
                cont = fetch_page_content(page, url, answer_keywords)
                if cont:
                    part_result.append(f"  详情: {cont[:1000]}")
    except Exception as e:
        part_result.append(f"搜索异常: {str(e)}")
    finally:
        context.close()
        browser.close()
        pw.stop()

    return "\n".join(part_result)


def search_and_collect_evidence(claims, answer=""):
    """使用线程池并发搜索 3 个关键词。"""
    claims_to_process = claims[:3]
    answer_keywords = list(set(re.findall(r'\d+\.?\d*', answer))) + claims_to_process

    evidence_parts = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
        futures = [executor.submit(search_single_claim, claim, answer_keywords)
                   for claim in claims_to_process]
        for future in futures:
            try:
                res = future.result()
                evidence_parts.append(res)
            except Exception as e:
                print(f"并发搜索异常: {e}")
                evidence_parts.append(f"搜索异常: {e}")

    return "\n\n".join(evidence_parts)[:4000]


def extract_claims(item):
    user_content = (
        f"提问时间：{item['time']}\n"
        f"用户提问：{item['question']}\n"
        f"AI 回答：{item['answer'][:3000]}"
    )
    response = call_llm(SYSTEM_PROMPT_EXTRACT, user_content)
    if not response:
        return [item['question']]

    claims = []
    try:
        claims = json.loads(response).get("claims", [])
    except:
        pass

    if not claims:
        m = re.search(r"```(?:json)?\s*\n?(.*?)\n?```", response, re.DOTALL)
        if m:
            try:
                claims = json.loads(m.group(1)).get("claims", [])
            except:
                pass

    if not claims:
        match = re.search(r'\{.*?\}', response, re.DOTALL)
        if match:
            try:
                obj = json.loads(match.group(0))
                claims = obj.get("claims", [])
            except:
                pass

    if not claims:
        start = response.find("{")
        if start != -1:
            stack = 0
            for i in range(start, len(response)):
                if response[i] == "{":
                    stack += 1
                elif response[i] == "}":
                    stack -= 1
                    if stack == 0:
                        try:
                            obj = json.loads(response[start:i+1])
                            claims = obj.get("claims", [])
                        except:
                            pass
                        break

    if claims:
        cleaned = []
        seen = set()
        for c in claims:
            if not isinstance(c, str):
                continue
            c = re.sub(r'[^\w\u4e00-\u9fa5\s]', '', c).strip()
            c = c[:20]
            if c and c not in seen:
                seen.add(c)
                cleaned.append(c)
            if len(cleaned) >= 5:
                break
        if cleaned:
            return cleaned

    return [item['question']]


def is_high_risk_answer(answer):
    high_risk_patterns = [
        r'(唯一|仅|必须|绝不|根本不会|完全正确)',
        r'\d+\s*[-:]\s*\d+',
        r'\d{4}年\d+月\d+日',
        r'\d+\.?\d*\s*(公里|米|亿元|万吨)',
    ]
    for pattern in high_risk_patterns:
        if re.search(pattern, answer):
            return True
    return False


def judge_with_evidence(item, evidence, history=None):
    parts = []

    if history and len(history) > 0:
        parts.append("<前序对话上下文>")
        recent_history = history[-2:]
        for i, q in enumerate(recent_history, 1):
            parts.append(f"[第{i}轮] 用户提问：{q}")
        parts.append("</前序对话上下文>\n")

    parts.append("<待校验的AI回答>")
    parts.append(f"提问时间：{item['time']}")
    parts.append(f"用户提问：{item['question']}")
    parts.append(f"AI回答内容：{item['answer']}")
    parts.append("</待校验的AI回答>")

    parts.append("\n<外部验证信源（Playwright抓取）>")
    parts.append("注意：以下仅为参考片段，可能存在缺失。请基于Playwright抓取的内容进行验证。")
    parts.append(evidence if evidence else "Playwright未返回有效内容。")
    parts.append("</外部验证信源>")

    prompt_text = "\n".join(parts)
    judge_prompt = get_judge_prompt()

    print(f"    投票 1/{VOTE_TIMES} (temperature=0.1)...")
    response = call_llm_with_search(judge_prompt, prompt_text, temperature=0.1)
    label, reason = parse_llm_response(response)

    if not label:
        print(f"    第1票解析失败，重试...")
        response = call_llm_with_search(judge_prompt, prompt_text, temperature=0.1)
        label, reason = parse_llm_response(response)

    if not label:
        return None, "投票未返回有效结果"

    if label == "0-主需存在事实错误":
        print(f"    第1票判0, 直接采纳")
        return label, reason

    if label == "2-无事实错误":
        answer = item.get("answer", "")
        if is_high_risk_answer(answer):
            print(f"    第1票判2且高风险回答, 追加投票...")
            votes = [(label, reason)]
            remaining_votes = VOTE_TIMES - 1

            if remaining_votes > 0:
                with concurrent.futures.ThreadPoolExecutor(max_workers=remaining_votes) as executor:
                    futures = [executor.submit(call_llm_with_search, judge_prompt, prompt_text, 2, 0.7)
                               for _ in range(remaining_votes)]
                    for future in concurrent.futures.as_completed(futures):
                        resp = future.result()
                        l, r = parse_llm_response(resp)
                        if l:
                            votes.append((l, r))
                            print(f"      追加投票结果: {l}")

            if votes:
                return majority_vote(votes)
        else:
            print(f"    第1票判2且非高风险, 直接采纳")
            return label, reason

    votes = [(label, reason)]
    remaining_votes = VOTE_TIMES - 1

    if remaining_votes > 0:
        print(f"    并发执行剩余{remaining_votes}票 (temperature=0.7)...")
        with concurrent.futures.ThreadPoolExecutor(max_workers=remaining_votes) as executor:
            futures = [executor.submit(call_llm_with_search, judge_prompt, prompt_text, 2, 0.7)
                       for _ in range(remaining_votes)]
            for future in concurrent.futures.as_completed(futures):
                resp = future.result()
                l, r = parse_llm_response(resp)
                if l:
                    votes.append((l, r))
                    print(f"      并发投票结果: {l}")

    if votes:
        return majority_vote(votes)
    return None, "投票未返回有效结果"


def majority_vote(votes):
    if not votes:
        return None, "无有效投票"

    label_counts = Counter(vote[0] for vote in votes)
    most_common = label_counts.most_common()

    if len(most_common) > 1 and most_common[0][1] == most_common[1][1]:
        # 平票时：严格优先，0 vs 2 取 0（主需错误）
        labels = [v[0] for v in votes]
        if "0-主需存在事实错误" in labels and "2-无事实错误" in labels:
            print(f"    平票检测: {most_common}, 0vs2严格优先取0")
            return "0-主需存在事实错误", f"平票, 严格优先取0. 投票结果: {labels}"
        elif "0-主需存在事实错误" in labels and "1-次需存在事实错误" in labels:
            print(f"    平票检测: {most_common}, 0vs1严格优先取0")
            return "0-主需存在事实错误", f"平票, 严格优先取0. 投票结果: {labels}"
        elif "1-次需存在事实错误" in labels and "2-无事实错误" in labels:
            print(f"    平票检测: {most_common}, 1vs2偏向严格取1")
            return "1-次需存在事实错误", f"平票, 偏向严格取1. 投票结果: {labels}"
        else:
            print(f"    平票检测: {most_common}, 取折中值1")
            return "1-次需存在事实错误", f"平票, 取折中值1. 投票结果: {labels}"

    return most_common[0][0], votes[0][1]


def reverse_check(item, evidence, label, reason):
    if label != "2-无事实错误":
        return label, reason

    answer = item.get("answer", "")
    if not is_high_risk_answer(answer):
        return label, reason

    # 弱证据阈值从200提升到500，证据不足时谨慎判2
    if not evidence or len(evidence) < 500:
        print(f"    反向校验: 判2但高风险+弱证据(<500字), 二次复核...")
        reverse_prompt = f"""你之前判断这个回答「无事实错误」。请严格复核，是否遗漏了错误？

回答内容：{answer[:1000]}

外部证据：{evidence[:1000] if evidence else '无'}

请重新严格判定（0/1/2），重点关注：
1. 绝对化表述是否有信源支持？
2. 具体数字/比分是否准确？
3. 时间声明是否正确？

输出JSON: {{"label": "...", "reason": "..."}}"""

        response = call_llm_with_search(get_judge_prompt(), reverse_prompt)
        new_label, new_reason = parse_llm_response(response)
        if new_label and new_label != "2-无事实错误":
            print(f"    反向校验发现漏判: {new_label}")
            return new_label, new_reason + " (反向校验发现漏判)"
    
    return label, reason


def parse_llm_response(response_text):
    if not response_text:
        return None, "API 调用失败"

    def extract_from_json(result):
        label = result.get("label")
        reason = result.get("reason") or result.get("reasoning", "")
        if "fact_checks" in result and isinstance(result["fact_checks"], list):
            checks = []
            for fc in result["fact_checks"]:
                claim = fc.get("claim", "")
                support = fc.get("evidence_support", "")
                detail = fc.get("detail", "")
                checks.append(f"[{support}] {claim} - {detail}")
            reason = f"{reason}\n(验证明细:\n" + "\n".join(checks) + ")"
        return label, reason

    m = re.search(r"```(?:json)?\s*\n?(.*?)\n?```", response_text, re.DOTALL)
    if m:
        try:
            return extract_from_json(json.loads(m.group(1)))
        except:
            pass

    match = re.search(r'\{.*?\}', response_text, re.DOTALL)
    if match:
        try:
            return extract_from_json(json.loads(match.group(0)))
        except:
            pass

    start = response_text.find("{")
    if start != -1:
        stack = 0
        for i in range(start, len(response_text)):
            if response_text[i] == "{":
                stack += 1
            elif response_text[i] == "}":
                stack -= 1
                if stack == 0:
                    try:
                        return extract_from_json(json.loads(response_text[start:i+1]))
                    except:
                        break

    return None, f"JSON 解析失败: {response_text[:150]}"


def validate_label(label):
    valid_labels = {"0-主需存在事实错误", "1-次需存在事实错误", "2-无事实错误"}
    if label in valid_labels:
        return label
    num_map = {"0": "0-主需存在事实错误", "1": "1-次需存在事实错误", "2": "2-无事实错误"}
    if str(label) in num_map:
        return num_map[str(label)]
    return None


def correct_label_by_reason(validated_label, reason):
    if not validated_label or not reason:
        return validated_label, reason

    r_lower = reason.lower()

    says_0 = any(kw in r_lower for kw in ["判定为0", "符合0级", "触发0级", "第0级", "0-主需"])
    says_1 = any(kw in r_lower for kw in ["判定为1", "符合1级", "触发1级", "第1级", "1-次需"])
    says_2 = any(kw in r_lower for kw in ["判定为2", "符合2级", "触发2级", "第2级", "2-无事实", "2级标准", "定为2级"])

    neg_err_pattern = re.compile(r'(未|无|不|非|没|缺乏|不存在|未见)\s*\S{0,10}(严重失真|核心崩塌|完全颠倒|结构性混淆|前提捏造|虚构填充|根本误判)')
    is_negated = bool(neg_err_pattern.search(reason))
    has_core_err = any(kw in r_lower for kw in ["严重失真", "核心崩塌", "完全颠倒", "结构性混淆", "前提捏造", "虚构填充", "根本误判"]) and not is_negated
    has_minor_err = any(kw in r_lower for kw in ["次要瑕疵", "细节偏差", "辅助数据偏差", "日期错误", "节假日错误", "背景信息错误", "唯一通道", "格式瑕疵"])

    is_future_context = any(kw in r_lower for kw in ["未来", "预测", "推演", "模拟", "2026", "动态预测"])
    lacks_future_data = any(kw in r_lower for kw in ["暂无数据", "缺乏信源", "未提供实时", "搜索不到", "格式瑕疵", "现汇现钞一致"])
    if is_future_context and lacks_future_data and not has_core_err:
        says_2 = True
        has_core_err = False
        has_minor_err = False

    corrected = False
    if validated_label == "0-主需存在事实错误" and (says_1 or says_2 or (has_minor_err and not has_core_err and not says_0)):
        target = "1-次需存在事实错误" if (says_1 or has_minor_err) else "2-无事实错误"
        validated_label = target
        reason += f"（系统修正：理由定性为{'1级' if target=='1-次需存在事实错误' else '2级'}，按规则修正）"
        corrected = True

    elif validated_label == "1-次需存在事实错误" and says_2 and not has_minor_err and not has_core_err:
        validated_label = "2-无事实错误"
        reason += "（系统修正：理由确认为2级/无实质偏差，按规则修正为2）"
        corrected = True

    elif validated_label == "2-无事实错误":
        if says_0 or has_core_err:
            validated_label = "0-主需存在事实错误"
            reason += "（系统修正：理由指出0级/核心错误，按规则修正为0）"
            corrected = True
        elif says_1 or has_minor_err:
            validated_label = "1-次需存在事实错误"
            reason += "（系统修正：理由指出1级/细节偏差，按规则修正为1）"
            corrected = True

    return validated_label, reason


def process_single_item(item, idx, total):
    t0 = time.time()
    has_history = len(item.get("history_question", [])) > 0
    history_tag = f" (多轮: 第{item['turn_number']}轮)" if has_history else ""

    print(f"\n{'-' * 60}")
    print(f"[{idx}/{total}] {item['id']}{history_tag}")
    print(f"  问题: {item['question'][:50]}...")

    quick = check_quick_path(item)
    if quick:
        label, reason = quick
        total_t = time.time() - t0
        print(f"  快速路径 | 总{total_t:.1f}s")
        return {"id": item["id"], "label": label, "reason": reason}

    print("  Step 1: 提取关键事实声明...")
    claims = extract_claims(item)
    print(f"    提取 {len(claims)} 条待验证事实")

    print("  Step 2: 并发搜索引擎取证...")
    evidence = search_and_collect_evidence(claims, item.get("answer", ""))
    print(f"    收集到 {len(evidence)} 字符的证据")

    print("  Step 3: LLM 动态自适应投票 + 综合判断...")
    history = item.get("history_question", [])
    label, reason = judge_with_evidence(item, evidence, history if history else None)
    validated_label = validate_label(label) if label else None

    if not validated_label:
        print("  首次解析失败，重试纯联网判断...")
        label, reason = judge_with_evidence(item, "", history if history else None)
        validated_label = validate_label(label) if label else None

    if not validated_label:
        print("  规则兜底: 尝试硬规则判断...")
        rule_label, rule_reason = rule_based_fallback(item, evidence)
        if rule_label:
            validated_label = rule_label
            reason = rule_reason
            print(f"    规则兜底命中: {rule_label}")

    if validated_label:
        old_label = validated_label
        validated_label, reason = reverse_check(item, evidence, validated_label, reason)
        if validated_label != old_label:
            print(f"  反向校验修正: {old_label} -> {validated_label}")

    if validated_label and reason:
        old_label = validated_label
        validated_label, reason = correct_label_by_reason(validated_label, reason)
        if validated_label != old_label:
            print(f"  系统修正: {old_label} -> {validated_label}")

    if not validated_label:
        validated_label = "2-无事实错误"
        reason = f"多次判断均未返回有效标签，默认无事实错误。原始响应: {str(reason)[:100]}"
        print(f"  兜底: 使用默认标签", file=sys.stderr)

    total_t = time.time() - t0
    print(f"  结果: {validated_label}")
    print(f"  理由: {reason[:80]}...")
    print(f"  总耗时: {total_t:.1f}s")

    return {"id": item["id"], "label": validated_label, "reason": reason}


def process_dataset(input_path, output_path):
    with open(input_path, "r", encoding="utf-8") as f:
        items = json.load(f)
    total = len(items)
    print(f"数据集加载完成: {total} 条数据\n")

    results = []
    t_start = time.time()

    for i, item in enumerate(items, 1):
        result = process_single_item(item, i, total)
        results.append(result)
        time.sleep(0.3)

    elapsed = time.time() - t_start

    out_dir = os.path.dirname(output_path)
    if out_dir and not os.path.exists(out_dir):
        os.makedirs(out_dir)

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)

    avg = elapsed / max(total, 1)
    est100 = avg * 100 / 60

    print(f"\n{'=' * 48}")
    print(f"结果: {output_path}")
    print(f"   {total}条 | 总耗时 {elapsed:.1f}s ({elapsed/60:.1f}分)")
    print(f"   平均 {avg:.1f}s/条 | 预估100条 ≈ {est100:.1f}分")
    if est100 <= 90:
        print(f"   达标! 在90分钟限制内!")
    else:
        print(f"   超出90分钟目标")
    print(f"{'=' * 48}")

    cnt = Counter(r["label"] for r in results)
    for lbl, c in sorted(cnt.items()):
        pct = c / len(results) * 100
        print(f"  {lbl}: {c} ({pct:.0f}%)")


def main():
    ap = argparse.ArgumentParser(description="AFC v16 优化版")
    ap.add_argument("--input", default="data.json")
    ap.add_argument("--output", default="output/results.json")
    args = ap.parse_args()

    if not os.path.exists(args.input):
        sys.exit(1)

    print("=" * 48)
    print(" AFC v18 冲刺版")
    print(f" 模型: {MODEL} | 搜索: Bing+百度 | 最大投票: {VOTE_TIMES}")
    print(" 优化: 相关性切片(去重) + 分针对齐 + 温度差分投票 + 并发搜索")
    print("=" * 48)

    process_dataset(args.input, args.output)


if __name__ == "__main__":
    main()
