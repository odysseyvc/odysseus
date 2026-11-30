/* Review questions: answer from memory, mark yourself, meet the question again later.
   Everything is kept in this browser's own storage. Nothing is sent anywhere, and the pages read the same without this script. */
(function () {
  "use strict";
  var KEY = "odysseus.review.v1";
  var DAY = 86400000;
  // Days until a question comes back, by level. A first right answer goes to level 1; a wrong one drops a level.
  var LADDER = [1, 5, 14, 30, 60, 120];

  function today() {
    var d = new Date();
    return Math.floor((d.getTime() - d.getTimezoneOffset() * 60000) / DAY);
  }
  function load() {
    try { return JSON.parse(localStorage.getItem(KEY) || "{}") || {}; } catch (e) { return {}; }
  }
  function save(state) {
    try { localStorage.setItem(KEY, JSON.stringify(state)); return true; } catch (e) { return false; }
  }
  function mark(state, id, ok) {
    var r = state[id] || { l: 0, n: 0 };
    r.l = ok ? Math.min((r.n ? r.l : 0) + 1, LADDER.length - 1) : Math.max((r.n ? r.l : 1) - 1, 0);
    r.n = (r.n || 0) + 1;
    r.d = today() + LADDER[r.l];
    delete r.s;
    state[id] = r;
    return r;
  }
  function days(n) { return n === 1 ? "1 day" : n + " days"; }
  function when(r) {
    if (!r) return "";
    if (r.s) return "Set aside";
    var left = r.d - today();
    return left <= 0 ? "Due for review" : "Back in " + days(left);
  }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text) e.textContent = text;
    return e;
  }
  function button(label, cls, fn) {
    var b = el("button", cls, label);
    b.type = "button";
    b.addEventListener("click", fn);
    return b;
  }

  /* In a chapter: each question gets its three buttons once its answer is open. */
  function chapter() {
    var sets = document.querySelectorAll("aside.review");
    if (!sets.length) return;
    var state = load();
    sets.forEach(function (set) {
      var qs = set.querySelectorAll("details.rq");
      var foot = el("p", "rfoot");
      set.appendChild(foot);
      function tally() {
        var done = 0;
        qs.forEach(function (q) { if (state[q.dataset.id]) done += 1; });
        foot.textContent = done ? done + " of " + qs.length + " answered. " : "";
        if (done) {
          var a = el("a", "", "Questions due for review");
          a.href = "study.html";
          foot.appendChild(a);
        }
      }
      qs.forEach(function (q) {
        var id = q.dataset.id;
        var status = el("span", "rstate", when(state[id]));
        q.querySelector("summary").appendChild(status);
        var bar = el("div", "rbar");
        function set_(r) {
          status.textContent = when(r);
          q.classList.toggle("answered", !!r);
          if (!save(state)) status.textContent += " (not saved: this browser blocks storage)";
          tally();
        }
        bar.appendChild(button("Remembered", "yes", function () { set_(mark(state, id, true)); }));
        bar.appendChild(button("Forgot", "no", function () { set_(mark(state, id, false)); }));
        bar.appendChild(button("Not for me", "skip", function () {
          state[id] = state[id] || { l: 0, n: 0 };
          state[id].s = 1;
          set_(state[id]);
        }));
        q.querySelector(".ra").appendChild(bar);
        q.classList.toggle("answered", !!state[id]);
      });
      tally();
    });
  }

  /* On the study page: the questions that are due, one at a time. */
  function session(box) {
    var all = window.ODYSSEUS_PROMPTS || [];
    var state = load();
    var byId = {};
    all.forEach(function (p) { byId[p.id] = p; });

    function counts() {
      var t = today(), kept = 0, due = [], next = null;
      Object.keys(state).forEach(function (id) {
        var r = state[id];
        if (!byId[id] || r.s) return;
        kept += 1;
        if (r.d <= t) due.push(byId[id]);
        else if (next === null || r.d < next) next = r.d;
      });
      return { kept: kept, due: due, next: next === null ? null : next - t };
    }

    function home(note) {
      var c = counts();
      box.innerHTML = "";
      if (note) box.appendChild(el("p", "rnote", note));
      var line = el("p", "rcount");
      line.innerHTML = "<b>" + c.due.length + "</b> due today <span>·</span> <b>" + c.kept + "</b> collected of " + all.length + " in the book";
      box.appendChild(line);
      if (!c.kept) {
        box.appendChild(el("p", "", "You have not collected any questions yet. They are set into the chapters, a few at the end of each section. Answer one there and it will come back here when it is due."));
      } else if (!c.due.length) {
        box.appendChild(el("p", "", c.next === null ? "Nothing is due." : "Nothing is due. The next question comes back in " + days(c.next) + "."));
      }
      var bar = el("div", "rbar");
      if (c.due.length) bar.appendChild(button("Review " + c.due.length + (c.due.length === 1 ? " question" : " questions"), "yes", function () { run(shuffle(c.due)); }));
      if (c.kept && !c.due.length) bar.appendChild(button("Review ten anyway", "", function () {
        var kept = Object.keys(state).filter(function (id) { return byId[id] && !state[id].s; }).map(function (id) { return byId[id]; });
        run(shuffle(kept).slice(0, 10));
      }));
      box.appendChild(bar);
      var tools = el("div", "rtools");
      tools.appendChild(button("Save my progress to a file", "", download));
      var pick = el("input");
      pick.type = "file"; pick.accept = "application/json,.json"; pick.hidden = true;
      pick.addEventListener("change", function () { upload(pick.files[0]); });
      tools.appendChild(pick);
      tools.appendChild(button("Load progress from a file", "", function () { pick.click(); }));
      tools.appendChild(button("Forget my progress", "", function () {
        if (window.confirm("Forget every answer recorded in this browser? This cannot be undone.")) {
          state = {};
          save(state);
          home("Progress forgotten.");
        }
      }));
      box.appendChild(tools);
    }

    function shuffle(list) {
      var a = list.slice();
      for (var i = a.length - 1; i > 0; i -= 1) {
        var j = Math.floor(Math.random() * (i + 1));
        var t = a[i]; a[i] = a[j]; a[j] = t;
      }
      return a;
    }

    function run(queue) {
      var total = queue.length, done = 0, again = {};
      function next() {
        if (!queue.length) { home("Done: " + done + (done === 1 ? " question" : " questions") + " reviewed."); return; }
        var p = queue.shift();
        box.innerHTML = "";
        var head = el("p", "rcount");
        var where = el("a", "", "Chapter " + p.n + ": " + p.title);
        where.href = p.ch + ".html#" + p.sec;
        head.appendChild(document.createTextNode((done + 1) + " of " + total + " · "));
        head.appendChild(where);
        box.appendChild(head);
        var q = el("p", "rq-q"); q.innerHTML = p.q; box.appendChild(q);
        var a = el("div", "ra"); a.innerHTML = p.a; a.hidden = true; box.appendChild(a);
        var bar = el("div", "rbar");
        var show = button("Show the answer", "yes", function () {
          a.hidden = false;
          bar.innerHTML = "";
          function answered(ok) {
            if (!again[p.id]) { mark(state, p.id, ok); save(state); }
            if (!ok && !again[p.id]) { again[p.id] = 1; queue.push(p); total += 1; }
            done += 1;
            next();
          }
          bar.appendChild(button("Remembered", "yes", function () { answered(true); }));
          bar.appendChild(button("Forgot", "no", function () { answered(false); }));
        });
        bar.appendChild(show);
        bar.appendChild(button("Stop", "skip", function () { home(""); }));
        box.appendChild(bar);
        show.focus();
      }
      next();
    }

    function download() {
      var blob = new Blob([JSON.stringify({ what: KEY, saved: today(), answers: state }, null, 1)], { type: "application/json" });
      var a = el("a");
      a.href = URL.createObjectURL(blob);
      a.download = "odysseus-review-progress.json";
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
    }
    function upload(file) {
      if (!file) return;
      var reader = new FileReader();
      reader.onload = function () {
        var got;
        try { got = JSON.parse(reader.result); } catch (e) { got = null; }
        if (!got || got.what !== KEY || typeof got.answers !== "object") { home("That file is not a progress file from this book."); return; }
        var n = 0;
        Object.keys(got.answers).forEach(function (id) {
          var r = got.answers[id];
          if (!r || typeof r.n !== "number" || typeof r.l !== "number") return;
          if (!state[id] || (r.n || 0) > (state[id].n || 0)) {
            state[id] = { l: Math.max(0, Math.min(LADDER.length - 1, r.l | 0)), n: r.n | 0, d: (r.d | 0) || today() };
            if (r.s) state[id].s = 1;
            n += 1;
          }
        });
        save(state);
        home("Loaded " + n + (n === 1 ? " answer." : " answers."));
      };
      reader.readAsText(file);
    }
    home("");
  }

  function start() {
    chapter();
    var box = document.getElementById("review-session");
    if (!box) return;
    var s = document.createElement("script");
    s.src = "assets/prompts.js";
    s.onload = function () { session(box); };
    s.onerror = function () { box.textContent = "The questions could not be loaded."; };
    document.head.appendChild(s);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
})();
