const setupComposer = () => {
    const textarea = document.getElementById("message-text");
    const fileInput = document.getElementById("data-file");
    const filePill = document.getElementById("selected-file-pill");
    const thread = document.getElementById("chat-thread");

    if (textarea) {
        const resize = () => {
            textarea.style.height = "auto";
            textarea.style.height = `${Math.min(textarea.scrollHeight, 200)}px`;
        };

        resize();
        textarea.addEventListener("input", resize);

        textarea.addEventListener("keydown", (event) => {
            if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
                event.preventDefault();
                const form = textarea.closest("form");
                if (form) {
                    form.requestSubmit();
                }
            }
        });

        document.querySelectorAll("[data-prompt]").forEach((button) => {
            button.addEventListener("click", () => {
                textarea.value = button.dataset.prompt || "";
                resize();
                const form = textarea.closest("form");
                if (form) {
                    form.requestSubmit();
                }
            });
        });
    }

    if (fileInput && filePill) {
        const syncFilePill = () => {
            const file = fileInput.files?.[0];
            if (!file) {
                filePill.hidden = true;
                filePill.textContent = "";
                return;
            }

            filePill.hidden = false;
            filePill.textContent = `Выбрано: ${file.name}`;
        };

        fileInput.addEventListener("change", syncFilePill);
        syncFilePill();
    }

    if (thread) {
        thread.scrollTop = thread.querySelector(".rules-memo") ? 0 : thread.scrollHeight;
    }
};

const toggleLoader = (show) => {
    const globalLoader = document.getElementById("global-loader");
    if (!globalLoader) {
        return;
    }
    globalLoader.style.display = show ? "inline-flex" : "none";
};

// Этап 6: сообщения хранятся в UTC (сервер не тронут), а показываем время
// в часовом поясе посетителя — Date сам переводит ISO-метку в локальное время.
const localizeMessageTimes = () => {
    document.querySelectorAll("[data-utc]").forEach((element) => {
        const iso = element.dataset.utc;
        const moment = new Date(iso);
        if (!iso || Number.isNaN(moment.getTime())) {
            return;
        }
        const now = new Date();
        const sameDay = moment.toDateString() === now.toDateString();
        element.textContent = moment.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
            + (sameDay ? "" : ` ${moment.toLocaleDateString([], { day: "2-digit", month: "2-digit" })}`);
        delete element.dataset.utc;
    });
};

// Этап 6: начало активной работы (первое сообщение/загрузка в чате)
// сворачивает блок «Демонстрационные примеры» — до него доберёмся позже вручную.
const collapseExamplesBlock = () => {
    const examplesBlock = document.getElementById("examples-block");
    if (examplesBlock && examplesBlock.open) {
        examplesBlock.open = false;
    }
};

// 26.11 (решение владельца): модальное ознакомление с правилами сервиса.
// 27.11, решение владельца: подтверждение — СЕРВЕРНО (нативная форма в модале
// POST /rules/ack → подписанная cookie rules_ack HttpOnly, 24 ч; состояние
// «принято» рендерится серверно в data-rules-ack). JS делает только UX:
// блокировка форм/кнопок страницы до принятия, кнопка «Принять» disabled,
// пока чекбокс не отмечен; крестик = НЕ принять (окно можно закрыть и
// открыть заново плашкой, блокировка остаётся). Слушатели делегированы
// document'у — переживают htmx-свопы (отказ без правил заменяет оболочку).
const _rulesControls = () =>
    document.querySelectorAll("button, textarea, input, select");

const _lockPageControls = () => {
    _rulesControls().forEach((el) => {
        if (el.type === "hidden") return;
        if (el.closest("#rules-overlay") || el.closest("#rules-reopen")) return;
        if (el.dataset.rulesLock === "skip") return;
        el.disabled = true;
    });
};

const _syncRulesAccept = () => {
    const checkbox = document.getElementById("rules-ack-checkbox");
    document.querySelectorAll("#rules-accept").forEach((button) => {
        button.disabled = !(checkbox && checkbox.checked);
    });
};

const _rulesGateLocked = () => {
    const overlay = document.getElementById("rules-overlay");
    if (!overlay) return false;
    return overlay.dataset.rulesAck !== "1"; // «0»/нет флага = не принято
};

const initRulesGate = () => {
    const overlay = document.getElementById("rules-overlay");
    if (!overlay || overlay.dataset.rulesAck === "1") {
        return; // нет модала или cookie подтверждена серверно — окно скрыто
    }
    if (!overlay.hidden) {
        _lockPageControls();
    }
    _syncRulesAccept();
};

const emitMetrikaGoals = () => {
    const shell = document.querySelector("[data-metrika-goals]");
    const counter = Number(document.documentElement.dataset.metrikaId);
    if (!shell || !counter || typeof window.ym !== "function") return;
    const goals = shell.dataset.metrikaGoals.split(",");
    delete shell.dataset.metrikaGoals;
    for (const goal of goals) {
        if (goal === "file_uploaded" || goal === "answer_received") {
            window.ym(counter, "reachGoal", goal);
        }
    }
};

document.addEventListener("DOMContentLoaded", () => {
    setupComposer();
    emitMetrikaGoals();
    localizeMessageTimes();
    initRulesGate();

    const password = document.getElementById("admin-password");
    const passwordToggle = document.getElementById("admin-password-toggle");
    if (password && passwordToggle) {
        passwordToggle.hidden = false;
        passwordToggle.addEventListener("click", () => {
            const show = password.type === "password";
            password.type = show ? "text" : "password";
            passwordToggle.textContent = show ? "Скрыть пароль" : "Показать пароль";
        });
    }

    // Делегированно: работает и для модала, пришедшего htmx-свопом (отказ без правил).
    document.addEventListener("change", (event) => {
        if (event.target && event.target.id === "rules-ack-checkbox") {
            _syncRulesAccept();
        }
    });
    document.addEventListener("click", (event) => {
        const target = event.target;
        if (!target || typeof target.closest !== "function") {
            return;
        }
        if (target.closest('a[href="#chat-help"]')) {
            const help = document.getElementById("chat-help");
            if (help) help.open = true;
        }
        const overlay = document.getElementById("rules-overlay");
        const strip = document.getElementById("rules-reopen");
        if (target.id === "rules-close" && overlay) {
            // Без принятия: диалог закрываем, плашку показываем, блокировка остаётся.
            overlay.hidden = true;
            if (strip) strip.hidden = false;
        } else if (target.id === "rules-reopen-btn" && overlay && strip) {
            strip.hidden = true;
            overlay.hidden = false;
        }
    });

    document.body.addEventListener("htmx:beforeRequest", (event) => {
        const form = event.detail?.elt?.closest?.("form.composer");
        if (form) {
            collapseExamplesBlock();
        }
        toggleLoader(true);
    });
    document.body.addEventListener("htmx:afterRequest", () => toggleLoader(false));
    document.body.addEventListener("htmx:afterSwap", () => {
        toggleLoader(false);
        setupComposer();
        localizeMessageTimes();
        emitMetrikaGoals();
    });
});
