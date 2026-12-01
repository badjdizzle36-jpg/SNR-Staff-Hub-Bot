document.addEventListener("DOMContentLoaded", () => {
    const root = document.getElementById("kitchen-rush");
    if (!root) return;
    const app = document.getElementById("customer-app");
    const find = id => root.querySelector("#" + id);
    const play = find("rush-start");
    const board = find("rush-board");
    const serve = find("rush-serve");
    const undo = find("rush-undo");
    const clear = find("rush-clear");
    const status = find("rush-message");
    const clock = find("rush-clock");
    const fill = find("rush-time");
    const controls = [...root.querySelectorAll("[data-rush-food]")];
    const names = Object.fromEntries(controls.map(button => [button.dataset.rushFood, button.dataset.label]));
    const target = Number(root.dataset.target);
    let round;
    let token;
    let deadline = 0;
    let busy = false;
    let selected = [];
    let resultRetryAt = 0;
    let orderRequest = false;

    function setStatus(message, error = false) {
        status.textContent = message;
        status.dataset.tone = error ? "error" : "normal";
    }

    function roundIsLive() {
        return round && !round.finished && deadline > performance.now();
    }

    function canPlay() {
        return !busy && roundIsLive();
    }

    function countFoods(foods) {
        const counts = new Map();
        for (const food of foods) counts.set(food, (counts.get(food) || 0) + 1);
        return counts;
    }

    function foodLabel(food, count) {
        return count > 1 ? count + " × " + names[food] : names[food];
    }

    function renderSelection() {
        const counts = countFoods(selected);
        const enabled = canPlay();
        for (const button of controls) {
            const count = counts.get(button.dataset.rushFood) || 0;
            button.disabled = !roundIsLive();
            button.toggleAttribute("data-picked", count > 0);
            button.querySelector(".rush-quantity").textContent = count || "";
        }
        find("rush-selection").textContent = counts.size
            ? "On tray · " + [...counts].map(([food, count]) => foodLabel(food, count)).join(" + ")
            : "Tray empty";
        serve.disabled = clear.disabled = undo.disabled = !enabled || !selected.length;
    }

    function renderTicket() {
        const ticket = find("rush-ticket");
        const items = [...countFoods(round.foods)].map(([food, count]) => foodLabel(food, count));
        if (ticket.dataset.items !== JSON.stringify(items)) {
            ticket.dataset.items = JSON.stringify(items);
            ticket.replaceChildren(...items.map(label => {
                const item = document.createElement("li");
                item.textContent = label;
                return item;
            }));
        }
        find("rush-ticket-number").textContent = String(round.ticket + 1).padStart(2, "0");
        find("rush-mode").textContent = round.ranked ? "Daily Rush" : "Practice";
        find("rush-target").textContent = round.ranked
            ? (round.score >= target ? "Bonus target reached" : (target - round.score) + " points to daily bonus")
            : "";
    }

    function renderClock() {
        const remaining = Math.max(0, (deadline - performance.now()) / 1000);
        const label = Math.ceil(remaining) + "s";
        if (clock.textContent !== label) clock.textContent = label;
        fill.value = remaining;
        fill.parentElement.toggleAttribute("data-low", remaining <= 10);
        return remaining;
    }

    function render(state) {
        token = state.token;
        const justFinished = round && !round.finished && state.round?.finished;
        round = state.round;
        deadline = performance.now() + (round?.remaining || 0);
        const active = Boolean(round && !round.finished);
        app.querySelectorAll("[data-loyalty-balance]").forEach(balance => {
            balance.textContent = state.loyalty_points.toLocaleString("en-GB");
        });
        app.querySelectorAll("[data-points-cost]").forEach(option => {
            option.disabled = Number(option.dataset.pointsCost) > state.loyalty_points;
        });
        find("rush-lobby").hidden = active;
        board.hidden = !active;
        root.toggleAttribute("data-playing", active);
        play.textContent = state.played ? "Play practice round" : "Start Daily Rush";
        find("rush-score").textContent = (round?.score || 0).toLocaleString("en-GB");
        find("rush-best").textContent = state.best.toLocaleString("en-GB");
        find("rush-streak").textContent = round?.streak || 0;
        if (active) {
            renderTicket();
            renderClock();
        }
        const list = find("rush-leaders");
        list.replaceChildren(...state.leaderboard.map(({name, score}) => {
            const item = document.createElement("li");
            const title = document.createElement("span");
            const points = document.createElement("strong");
            title.textContent = name;
            points.textContent = score.toLocaleString("en-GB");
            item.append(title, points);
            return item;
        }));
        find("rush-empty").hidden = state.leaderboard.length > 0;

        find("rush-intro").hidden = Boolean(round);
        find("rush-result").hidden = !round?.finished;
        if (round?.finished) {
            find("rush-result-title").textContent = round.ranked ? "Daily Rush complete" : "Practice complete";
            find("rush-result-detail").textContent = round.earned ? "You earned one loyalty point."
                : round.ranked ? "Your score is saved to your ranked results." : "Your practice round counts towards your personal best.";
        }
        find("rush-reward").textContent = state.reward ? "Today’s bonus point is on your account."
            : state.played ? "Next Daily Rush opens at midnight UK time."
            : "Score " + target.toLocaleString("en-GB") + " in your Daily Rush to earn one loyalty point.";
        setStatus(justFinished ? "Round complete. Final score " + round.score + "." : state.feedback || "",
            state.feedback.startsWith("Wrong"));
        return justFinished;
    }

    async function request(action, payload = {}) {
        if (busy) return;
        busy = true;
        play.disabled = true;
        renderSelection();
        let focus;
        try {
            const options = action === "state" ? {cache:"no-store"} : {
                method: "POST",
                body: new URLSearchParams({action, token:token || "", ...payload})
            };
            const response = await fetch("/kitchen-rush", options);
            const state = await response.json();
            if (!response.ok) throw new Error(state.error || "Please try again.");
            if (state.round?.id !== round?.id || state.round?.ticket !== round?.ticket || state.feedback || state.round?.finished) {
                selected = [];
            }
            const finished = render(state);
            if (finished) focus = play;
            else if (action === "start" && !board.hidden) focus = controls[0];
        } catch (error) {
            setStatus(error.message || "The kitchen couldn’t connect. Try again.", true);
            if (!token) play.textContent = "Retry loading Kitchen Rush";
        } finally {
            busy = false;
            play.disabled = false;
            renderSelection();
            if (focus && location.hash === "#arcade") {
                focus.focus({preventScroll:true});
                if (action === "start") root.scrollIntoView({block:"start"});
            }
        }
    }

    function pick(food) {
        if (!canPlay() || selected.length >= 4) return;
        selected.push(food);
        renderSelection();
    }

    function serveTicket() {
        if (canPlay() && selected.length) {
            request("serve", {round_id:round.id, ticket:round.ticket, foods:selected.join(",")});
        }
    }

    play.addEventListener("click", () => request(token ? "start" : "state"));
    for (const button of controls) {
        button.addEventListener("click", () => pick(button.dataset.rushFood));
    }
    clear.addEventListener("click", () => { selected = []; renderSelection(); });
    undo.addEventListener("click", () => { selected.pop(); renderSelection(); });
    serve.addEventListener("click", serveTicket);

    document.addEventListener("keydown", event => {
        if (location.hash !== "#arcade" || !canPlay() || event.repeat || event.ctrlKey || event.altKey ||
            event.metaKey || event.shiftKey || event.defaultPrevented ||
            event.target.closest("input, textarea, select, [contenteditable], [role=dialog]")) return;
        const button = /^[1-4]$/.test(event.key) ? controls[Number(event.key) - 1] : null;
        if (button) {
            event.preventDefault();
            pick(button.dataset.rushFood);
        } else if (event.key.toLowerCase() === "s" && selected.length) {
            event.preventDefault();
            serveTicket();
        }
    });

    setInterval(() => {
        if (!round || round.finished) return;
        if (!renderClock() && !busy && performance.now() > resultRetryAt) {
            resultRetryAt = performance.now() + 2500;
            request("state");
        }
    }, 150);

    const orderLabels = {
        pending:"Waiting for staff", accepted:"Preparing", on_way:"Driver on the way",
        arrived:"Driver has arrived", ready_for_pickup:"Ready for collection",
        processing:"Confirming payment", paid:"Order complete", cancelled:"Cancelled",
        wasted_journey:"Delivery unsuccessful"
    };
    async function refreshOrder() {
        if (location.hash !== "#arcade" || orderRequest) return;
        orderRequest = true;
        try {
            const response = await fetch("/order-status");
            if (!response.ok) return;
            const data = await response.json();
            const banner = find("rush-order");
            const active = data.id && orderLabels[data.status];
            banner.hidden = !active;
            const label = active ? "Order #" + data.id + " · " + active : "";
            if (find("rush-order-label").textContent !== label) find("rush-order-label").textContent = label;
        } catch (error) {
            // A brief network interruption leaves the most recent status visible.
        } finally {
            orderRequest = false;
        }
    }
    const onArcade = () => {
        if (location.hash === "#arcade") {
            request("state");
            refreshOrder();
        }
    };
    window.addEventListener("hashchange", onArcade);
    // The existing tab controller uses pushState, which does not emit hashchange.
    document.addEventListener("click", event => {
        if (event.target.closest('[data-tab-target="arcade"]')) onArcade();
    });
    app.addEventListener("keydown", event => {
        if (event.defaultPrevented && event.target.closest('[role="tab"]') &&
            ["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) {
            queueMicrotask(onArcade);
        }
    });
    setInterval(refreshOrder, 4000);
    onArcade();
});
