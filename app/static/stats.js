// 統計頁的日期與游標提示。
//
// 跟 filters.js 同一個規矩：這裡不算任何數字。改完日期把期間送回後端，拿回
// 重畫好的那一張卡換掉 —— SVG 只有 app/charts.py 一份實作，前端自己再畫一套，
// 畫面與表格檢視遲早會對不起來。
//
// 每張卡各送各的：期間是一張卡自己的事，一起送會變成「一組日期管全部」，
// 那正是這一頁不要的東西。
(function () {
  const cards = document.querySelectorAll("[data-panel]");
  if (!cards.length) return;

  const DEBOUNCE_MS = 250; // 日期欄位用鍵盤改時會一個數字一個數字地觸發
  // 慢到這個程度才顯示「正在換」。快取命中時大約 30ms 就回來了，無條件加
  // loading 只會閃一下，比不加還難看
  const SPINNER_AFTER_MS = 120;
  const SWAP_MS = 200;     // 與 app.css 的 .chart transition 同步
  const still = matchMedia("(prefers-reduced-motion: reduce)");

  /** 換掉一張卡的內容：舊的淡出、高度順過去、新的淡入。
   *
   * 高度要自己接：新舊內容的高度常常不一樣（排行少幾列、月度少幾個桶），
   * 直接換的話這張卡會瞬間縮一截，底下每一張卡跟著跳。
   */
  function swap(target, html) {
    if (still.matches) {
      target.innerHTML = html;
      return;
    }
    const before = target.offsetHeight;
    target.classList.add("swapping");
    target.style.height = `${before}px`;
    target.innerHTML = html;

    // 量新高度要先放開高度。鎖著量 scrollHeight 的話，新內容比舊的矮時量到的
    // 是舊高度（scrollHeight 不會小於 height）—— 起點等於終點，transition 不跑，
    // 200ms 後解鎖時整塊硬跳一下，比不做過渡還糟
    target.style.height = "auto";
    const after = target.offsetHeight;
    target.style.height = `${before}px`;
    void target.offsetHeight;  // 逼瀏覽器收下起點，否則同一幀的兩個值會被合併
    target.style.height = `${after}px`;
    clearTimeout(target._settle);
    target._settle = setTimeout(() => {
      // 高度交還給內容：留著寫死的 px，視窗一縮圖變高就會被裁掉
      target.style.height = "";
      target.classList.remove("swapping");
    }, SWAP_MS);
  }

  function syncUrl() {
    // 網址帶著五張卡的期間，重整與分享連結都回得到同一個畫面
    const params = new URLSearchParams(location.search);
    for (const card of cards) {
      const pick = card.querySelector("[data-range]");
      if (!pick) continue;
      params.set(`${card.dataset.panel}.from`, pick.querySelector("input.from").value);
      params.set(`${card.dataset.panel}.to`, pick.querySelector("input.to").value);
      const show = card.querySelector("[data-show]");
      if (show) params.set(`${card.dataset.panel}.show`, show.value);
    }
    history.replaceState(null, "", `?${params.toString()}`);
  }

  function wire(card) {
    const name = card.dataset.panel;
    const pick = card.querySelector("[data-range]");
    const target = card.querySelector("[data-chart]");
    if (!pick || !target) return;
    const from = pick.querySelector("input.from");
    const to = pick.querySelector("input.to");
    const warn = pick.querySelector(".warn");
    const buttons = [...pick.querySelectorAll(".quick button")];
    const show = card.querySelector("[data-show]"); // 只有發放排行有
    let timer = null;
    let slow = null;     // 到點才掛 loading 的那個計時器
    let inflight = null; // 新的請求要蓋掉舊的，否則慢的那個會後到而覆蓋

    async function reload() {
      if (!from.value || !to.value) return;
      if (from.value > to.value) {
        // 擋在前端只是省一趟來回；後端照樣會判一次，網址直接改也擋得住
        warn.textContent = "起訖日反了";
        return;
      }
      warn.textContent = "";
      let url = `/stats/panel/${name}?from=${from.value}&to=${to.value}`;
      if (show) url += `&show=${encodeURIComponent(show.value)}`;
      const mine = (inflight = fetch(url, { headers: { "X-Requested-With": "fetch" } }));
      clearTimeout(slow);
      slow = setTimeout(() => target.classList.add("loading"), SPINNER_AFTER_MS);
      try {
        const res = await mine;
        if (mine !== inflight) return;   // 後到的舊回應不准蓋掉新的
        if (!res.ok) throw new Error(res.status);
        swap(target, await res.text());
        syncUrl();
      } catch (err) {
        // 失敗時留著舊的圖，只說一聲 —— 清空畫面會讓人以為「這段沒資料」
        warn.textContent = "重畫失敗，請再試一次";
      } finally {
        // 只有最新那一筆負責收尾：慢的那個回來時畫面早就是別人的了
        if (mine === inflight) {
          clearTimeout(slow);
          target.classList.remove("loading");
        }
      }
    }

    function markQuick() {
      // 日期一改，按鈕就不再代表現在看的那一段
      const match = buttons.find(
        (b) => b.dataset.from === from.value && b.dataset.to === to.value
      );
      for (const b of buttons) b.classList.toggle("on", b === match);
    }

    for (const input of [from, to]) {
      input.addEventListener("change", () => {
        markQuick();
        clearTimeout(timer);
        timer = setTimeout(reload, DEBOUNCE_MS);
      });
    }

    if (show) show.addEventListener("change", reload);

    for (const button of buttons) {
      button.addEventListener("click", () => {
        from.value = button.dataset.from;
        to.value = button.dataset.to;
        markQuick();
        reload();
      });
    }
  }

  cards.forEach(wire);

  // 游標旁的數值。長條與圓點自己帶 data-tip，換圖之後不必重新綁 —— 事件掛在
  // document 上，不是掛在那些被換掉的節點上
  const tip = document.getElementById("tip");
  if (!tip) return;
  document.addEventListener("mouseover", (e) => {
    const hit = e.target.closest("[data-tip]");
    if (!hit) {
      tip.style.opacity = 0;
      return;
    }
    tip.textContent = hit.getAttribute("data-tip");
    tip.style.opacity = 1;
  });
  document.addEventListener("mousemove", (e) => {
    if (tip.style.opacity === "0") return;
    const box = tip.getBoundingClientRect();
    let x = e.clientX + 14;
    let y = e.clientY - box.height - 10;
    if (x + box.width > innerWidth - 8) x = e.clientX - box.width - 14;
    if (y < 8) y = e.clientY + 16;
    tip.style.left = `${x}px`;
    tip.style.top = `${y}px`;
  });
})();
