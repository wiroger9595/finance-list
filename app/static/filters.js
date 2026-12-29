// 篩選列的即時反應。
//
// 刻意不在這裡做任何比對邏輯：打字之後把條件送回後端，拿回重畫好的表格片段
// 換掉。「什麼叫符合條件」只有 app/table_filters.py 一份實作 —— 前端自己再寫
// 一套，畫面與匯出遲早對不起來，而那是最難發現的錯。
//
// 這支程式只做三件事：延遲送出、換掉表格、把條件同步到網址與匯出連結。
(function () {
  const form = document.querySelector("[data-filters]");
  if (!form) return;

  // let 不是 const：replaceWith 之後舊節點就脫離 DOM 了，不重新綁定的話
  // 第二次篩選會對著一個不在畫面上的節點做事，看起來像「只能篩一次」
  let table = document.querySelector("[data-table]");
  let count = document.querySelector("[data-count]");
  const DEBOUNCE_MS = 300;        // 打字中途不要每個字都打一次後端
  let timer = null;
  let inflight = null;            // 新的請求要蓋掉舊的，否則慢的那個會後到而覆蓋

  function query() {
    const params = new URLSearchParams();
    for (const [name, value] of new FormData(form)) {
      if (String(value).trim() !== "") params.set(name, value);
    }
    return params;
  }

  function syncLinks(params) {
    // 網址可分享、可重整；用 replaceState 不留一堆歷史記錄
    const qs = params.toString();
    history.replaceState(null, "", qs ? `?${qs}` : location.pathname);
    for (const link of form.querySelectorAll("[data-export]")) {
      const url = new URL(link.href, location.origin);
      const format = url.searchParams.get("format");
      const next = new URLSearchParams(params);
      next.set("format", format);
      link.href = `${url.pathname}?${next.toString()}`;
    }
  }

  async function refresh() {
    const params = query();
    syncLinks(params);

    const request = new URLSearchParams(params);
    request.set("partial", "1");
    if (inflight) inflight.abort();
    inflight = new AbortController();
    form.classList.add("loading");
    try {
      const response = await fetch(`${location.pathname}?${request}`, {
        signal: inflight.signal,
        headers: { "x-requested-with": "fetch" },
      });
      if (!response.ok) return;           // 失敗就維持現在的表格，不要清空
      const html = await response.text();
      const parsed = new DOMParser().parseFromString(html, "text/html");
      const nextTable = parsed.querySelector("[data-table]");
      const nextCount = parsed.querySelector("[data-count]");
      if (nextTable) { table.replaceWith(nextTable); table = nextTable; }
      if (nextCount && count) { count.replaceWith(nextCount); count = nextCount; }
    } catch (err) {
      if (err.name !== "AbortError") console.error("[filters]", err);
    } finally {
      form.classList.remove("loading");
    }
  }

  function schedule() {
    clearTimeout(timer);
    timer = setTimeout(refresh, DEBOUNCE_MS);
  }

  // 載入當下就同步一次。使用者可能直接開一個帶條件的網址（書籤、別人傳的
  // 連結、重整）就按匯出 —— 那時還沒有任何 input/change 事件發生過，匯出
  // 連結會停在「全部」，送出去的是整張表，而且整張表都會被蓋上匯出章。
  //
  // 會把網址重寫成 query() 的內容，所以凡是後端會讀的參數都必須在這張 form
  // 裡（週表的期間就是篩選列第一個「發放日」）—— 漏掉的那個一進頁面就從
  // 網址上消失，重整、上一頁、確認頁的「返回週表」就全部掉回預設值。
  syncLinks(query());

  form.addEventListener("input", schedule);
  form.addEventListener("change", refresh);      // 下拉與日期選完就直接送
  form.addEventListener("submit", (e) => { e.preventDefault(); refresh(); });
  form.querySelector("[data-clear]").addEventListener("click", () => {
    form.reset();
    for (const input of form.querySelectorAll("input:not([data-keep])")) input.value = "";
    // data-keep 的欄位不是篩選條件，是匯出要用的設定，清掉只會讓人困惑
    for (const select of form.querySelectorAll("select:not([data-keep])")) select.value = "";
    refresh();
  });
})();
