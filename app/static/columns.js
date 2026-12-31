// 欄位顯示的「全選／全不選」。
//
// 三張表共用一顆：這一頁的勾選幾乎都是整批開關，一張表一顆只是把同一個
// 動作拆成三次。按鈕放在表單外面，所以它不屬於任何一張 form —— 改完還是
// 要各自按儲存，那是三張 form 本來就分開的設計。
//
// 按鈕由這支程式插進去，不寫在模板裡：沒有 JS 它就完全不能用，先把一顆
// 按鈕畫出來再讓人按了沒反應，比根本沒有這顆按鈕更糟。
(function () {
  const forms = [...document.querySelectorAll("form.columns")];
  const boxes = forms.flatMap((form) => [
    ...form.querySelectorAll("input[name='show']"),
  ]);
  if (!boxes.length) return;

  const bar = document.createElement("div");
  bar.className = "actions";
  const button = document.createElement("button");
  button.type = "button";   // 預設是 submit，不指定會按一下就把表單存出去
  button.className = "link";
  button.dataset.toggleAll = "";   // 導覽列也有 button.link，要認得出是哪一顆
  bar.append(button);
  forms[0].before(bar);

  // 文字講的是「按下去會發生什麼」，所以全部勾著的時候顯示的是「全不選」
  function sync() {
    button.textContent = boxes.every((box) => box.checked) ? "全不選" : "全選";
  }

  button.addEventListener("click", function () {
    const next = !boxes.every((box) => box.checked);
    for (const box of boxes) box.checked = next;
    sync();
  });
  for (const box of boxes) box.addEventListener("change", sync);
  sync();
})();
