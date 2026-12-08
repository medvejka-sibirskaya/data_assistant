(() => {
    "use strict";

    document.addEventListener("change", (event) => {
        const fileInput = event.target;
        if (!(fileInput instanceof HTMLInputElement) || fileInput.name !== "data_file") return;
        const field = fileInput.form?.querySelector("[data-pdf-source-page]");
        if (!field) return;
        const isPdf = /\.pdf$/i.test(fileInput.files?.[0]?.name || "");
        const page = field.querySelector("input");
        field.hidden = !isPdf;
        page.disabled = !isPdf;
        if (!isPdf) page.value = "1";
    });

    let library;
    function loadLibrary() {
        if (typeof window.html2pdf === "function") return Promise.resolve(window.html2pdf);
        if (!library) {
            library = new Promise((resolve, reject) => {
                const script = document.createElement("script");
                script.src = "/static/vendor/html2pdf-0.14.0.bundle.min.js";
                script.onload = () => {
                    if (typeof window.html2pdf === "function") resolve(window.html2pdf);
                    else {
                        script.remove();
                        reject(new Error("Не удалось запустить генератор PDF."));
                    }
                };
                script.onerror = () => {
                    script.remove();
                    reject(new Error("Не удалось загрузить генератор PDF. Попробуйте ещё раз."));
                };
                document.head.append(script);
            }).catch((error) => { library = null; throw error; });
        }
        return library;
    }

    function waitForImage(image) {
        const loaded = image.complete
            ? Promise.resolve()
            : new Promise((resolve, reject) => {
                image.addEventListener("load", resolve, { once: true });
                image.addEventListener("error", reject, { once: true });
            });
        return loaded.then(() => {
            if (!image.naturalWidth) throw new Error("Один из графиков не загрузился. Откройте отчёт и повторите.");
            return typeof image.decode === "function" ? image.decode() : undefined;
        });
    }

    async function prepare(report, scope) {
        const slot = report.querySelector("[data-report-charts]");
        const graphElements = Array.from(scope.querySelectorAll("[data-report-chart]"));
        const charts = graphElements.filter((img) => img instanceof HTMLImageElement);
        if (!slot || !charts.length) return;
        for (const source of charts) {
            await waitForImage(source);
            const figure = document.createElement("figure");
            const image = document.createElement("img");
            image.className = "report-chart";
            image.alt = source.alt || "Диаграмма";
            // Используем уже загруженный график: новый запрос к серверу не нужен.
            const canvas = document.createElement("canvas");
            canvas.width = source.naturalWidth;
            canvas.height = source.naturalHeight;
            canvas.getContext("2d").drawImage(source, 0, 0);
            image.src = canvas.toDataURL("image/png");
            figure.append(image);
            const cap = document.createElement("figcaption");
            cap.textContent = source.alt || "Диаграмма";
            figure.append(cap);
            slot.append(figure);
            await waitForImage(image);
        }
        slot.querySelector("[data-report-no-charts]")?.remove();
    }

    document.addEventListener("click", async (event) => {
        const button = event.target instanceof Element ? event.target.closest("[data-download-pdf]") : null;
        if (!button || button.disabled) return;
        const scope = button.closest("[data-pdf-report-scope]");
        const template = scope?.querySelector("template[data-pdf-report]");
        const state = button.parentElement.querySelector("[data-pdf-status]");
        if (!template || !state) return;
        const mount = document.createElement("div");
        mount.className = "pdf-report-offscreen";
        mount.setAttribute("aria-hidden", "true");
        const report = template.content.firstElementChild.cloneNode(true);
        const visible = scope.closest("#page-shell")?.querySelector("[data-report-display-table]");
        if (visible && !scope.classList.contains("message")) {
            const target = report.querySelector("[data-report-data] table");
            if (target) target.replaceWith(visible.cloneNode(true));
        }
        mount.append(report);
        document.body.append(mount);
        button.disabled = true;
        button.setAttribute("aria-busy", "true");
        state.classList.add("pdf-is-busy");
        state.textContent = "Готовлю PDF…";
        try {
            const pdf = await loadLibrary();
            report.querySelector("[data-report-date]").textContent = new Date().toLocaleDateString("ru-RU");
            await prepare(report, scope);
            const safe = (report.dataset.fileName || "Отчёт").replace(/[\\/:*?"<>|\u0000-\u001f]/g, "_").slice(0, 120);
            await pdf().set({
                margin: [10, 9, 10, 9],
                filename: safe + " — отчёт.pdf",
                image: { type: "jpeg", quality: 0.95 },
                html2canvas: { scale: 1.5, backgroundColor: "#fffcf5", logging: false, scrollX: 0, scrollY: 0 },
                jsPDF: { unit: "mm", format: "a4", orientation: "portrait", compress: true },
                pagebreak: { mode: ["css"], avoid: ["tr", "figure", ".report-heading"] },
                enableLinks: false,
            }).from(report).save();
            state.textContent = "PDF готов.";
        } catch (error) {
            state.textContent = error?.message?.startsWith("Один из графиков") ||
                                error?.message?.startsWith("Не удалось загрузить генератор")
                ? error.message : "Не удалось сформировать PDF. Попробуйте ещё раз.";
        } finally {
            mount.remove();
            state.classList.remove("pdf-is-busy");
            button.disabled = false;
            button.removeAttribute("aria-busy");
        }
    });
})();
