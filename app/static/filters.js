// 篩選列的即時反應。
//
// 刻意不在這裡做任何比對邏輯：打字之後把條件送回後端，拿回重畫好的表格片段
// 換掉。「什麼叫符合條件」只有 app/table_filters.py 一份實作 —— 前端自己再寫
// 一套，畫面與匯出遲早對不起來，而那是最難發現的錯。
//
// 這支程式只做四件事：延遲送出、換掉表格、把條件同步到網址與匯出連結，
// 以及換頁（上一頁／下一頁與跳頁下拉）。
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
      // 匯出不分頁 —— 帶著 page 進匯出網址只會讓人以為出的是這一頁
      next.delete("page");
      next.delete("per_page");
      // 格式現在在確認頁選，連結上通常沒有。不判斷的話會寫出 format=null，
      // 而後端拿到那個字串既不是 xlsx 也不是 csv
      if (format) next.set("format", format);
      link.href = `${url.pathname}?${next.toString()}`;
    }
  }

  // 不給 params 就從篩選列現讀。換頁是唯一會指定的情況：那組條件來自分頁
  // 連結，裡面多一個 page —— 而篩選列裡沒有 page，所以改條件自然回到第一頁，
  // 不必特地把它清掉（在第 7 頁打字卻看到空白就是這樣來的）。
  async function refresh(params = query()) {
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
    timer = setTimeout(() => refresh(), DEBOUNCE_MS);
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
  // 包一層而不是直接把 refresh 當 handler：那樣會把 Event 物件當成 params 收下
  form.addEventListener("change", () => refresh());   // 下拉與日期選完就直接送
  form.addEventListener("submit", (e) => { e.preventDefault(); refresh(); });
  // 換頁。連結本身是可以直接按的（後端算好 href），這裡攔下來改成只換表格 ——
  // 整頁重載會把篩選列的游標與捲動位置一起弄掉。分頁列每次重畫都是新節點，
  // 所以綁在 document 上用委派，不是綁在連結上。
  document.addEventListener("click", (event) => {
    const link = event.target.closest("[data-page]");
    if (!link || event.metaKey || event.ctrlKey || event.shiftKey) return;
    event.preventDefault();
    refresh(new URL(link.href, location.origin).searchParams);
  });

  // 跳頁下拉。跟換頁連結同一條路：同樣是委派（分頁列每次重畫都是新節點），
  // 同樣只換表格。條件取自網址而不是篩選列 —— 網址每次 refresh 都被
  // syncLinks 重寫成最新的，而篩選列裡沒有 per_page 以外的分頁參數。
  document.addEventListener("change", (event) => {
    const select = event.target.closest("[data-page-jump]");
    if (!select) return;
    const params = new URLSearchParams(location.search);
    params.set("page", select.value);
    refresh(params);
  });

  form.querySelector("[data-clear]").addEventListener("click", () => {
    form.reset();
    for (const input of form.querySelectorAll("input:not([data-keep])")) input.value = "";
    // data-keep 的欄位不是篩選條件，是匯出要用的設定，清掉只會讓人困惑
    for (const select of form.querySelectorAll("select:not([data-keep])")) select.value = "";
    refresh();
  });
})();
