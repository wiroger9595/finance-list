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

  function syncUrl() {
    // 網址帶著五張卡的期間，重整與分享連結都回得到同一個畫面
    const params = new URLSearchParams(location.search);
    for (const card of cards) {
      const pick = card.querySelector("[data-range]");
      if (!pick) continue;
      params.set(`${card.dataset.panel}.from`, pick.querySelector("input.from").value);
      params.set(`${card.dataset.panel}.to`, pick.querySelector("input.to").value);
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
    let timer = null;
    let inflight = null; // 新的請求要蓋掉舊的，否則慢的那個會後到而覆蓋

    async function reload() {
      if (!from.value || !to.value) return;
      if (from.value > to.value) {
        // 擋在前端只是省一趟來回；後端照樣會判一次，網址直接改也擋得住
        warn.textContent = "起訖日反了";
        return;
      }
      warn.textContent = "";
      const url = `/stats/panel/${name}?from=${from.value}&to=${to.value}`;
      const mine = (inflight = fetch(url, { headers: { "X-Requested-With": "fetch" } }));
      try {
        const res = await mine;
        if (mine !== inflight) return;
        if (!res.ok) throw new Error(res.status);
        target.innerHTML = await res.text();
        syncUrl();
      } catch (err) {
        // 失敗時留著舊的圖，只說一聲 —— 清空畫面會讓人以為「這段沒資料」
        warn.textContent = "重畫失敗，請再試一次";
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
