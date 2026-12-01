document.addEventListener("DOMContentLoaded", () => {
    const root = document.getElementById("kitchen-rush");
    if (!root) return;
    const app = document.getElementById("customer-app");
    const find = id => root.querySelector("#" + id);
    const play = find("rush-start");
    const serve = find("rush-serve");
    const clear = find("rush-clear");
    const status = find("rush-message");
    const clock = find("rush-clock");
    const fill = find("rush-time");
    const controls = [...root.querySelectorAll("[data-rush-food]")];
    const names = Object.fromEntries(controls.map(button => [button.dataset.rushFood, button.dataset.label]));
    let round;
    let token;
    let deadline = 0;
    let busy = false;
    let selected = [];
    let resultRetryAt = 0;
    let orderRequest = false;

    function renderSelection() {
        for (const button of controls) {
            const count = selected.filter(food => food === button.dataset.rushFood).length;
            button.querySelector(".rush-quantity").textContent = count || "";
        }
        find("rush-selection").textContent = selected.length ? selected.map(food => names[food]).join(" + ") : "Nothing on the tray yet";
        serve.disabled = !selected.length || busy || !round || round.finished || deadline <= performance.now();
    }

    function render(state) {
        token = state.token;
        round = state.round;
        deadline = performance.now() + (round?.remaining || 0);
        const active = Boolean(round && !round.finished);
        app.querySelectorAll("[data-loyalty-balance]").forEach(balance => {
            balance.textContent = state.loyalty_points.toLocaleString("en-GB");
        });
        app.querySelectorAll("[data-points-cost]").forEach(option => {
            option.disabled = Number(option.dataset.pointsCost) > state.loyalty_points;
        });
        play.hidden = active;
        play.disabled = busy;
        play.textContent = state.played ? "Play practice round" : "Start Daily Rush";
        find("rush-board").hidden = !active;
        find("rush-score").textContent = round?.score || 0;
        find("rush-best").textContent = state.best;
        find("rush-streak").textContent = round?.streak || 0;
        const ticket = find("rush-ticket");
        const newTicket = active ? round.foods.map(food => names[food]).join(" + ") : "";
        if (ticket.textContent !== newTicket) ticket.textContent = newTicket;
        const list = find("rush-leaders");
        list.replaceChildren();
        for (const {name, score} of state.leaderboard) {
            const li = document.createElement("li");
            const title = document.createElement("span");
            const points = document.createElement("strong");
            title.textContent = name;
            points.textContent = score;
            li.append(title, points);
            list.append(li);
        }
        find("rush-empty").hidden = state.leaderboard.length > 0;
        find("rush-reward").textContent = state.reward ? "Today’s bonus point is on your account." :
            state.played && !active ? "Next ranked round opens at midnight UK time." :
                "Score 700 in your first round today to earn one loyalty point.";
        status.textContent = state.feedback || (active ? (round.ranked ? "Daily Rush" : "Practice") :
            round?.earned ? "Round complete. You earned one loyalty point!" :
                state.played && round ? "Round complete. Final score: " + round.score + "." : "");
        renderSelection();
    }

    async function request(action, payload = {}) {
        if (busy) return;
        busy = true;
        play.disabled = true;
        renderSelection();
        try {
            const options = action === "state" ? {} : {
                method: "POST",
                body: new URLSearchParams({action, token:token || "", ...payload})
            };
            const response = await fetch("/kitchen-rush", options);
            const state = await response.json();
            if (!response.ok) throw new Error(state.error || "Please try again.");
            if (action !== "state" || state.round?.ticket !== round?.ticket) selected = [];
            render(state);
            if (action === "start" && round && !round.finished) controls[0].focus({preventScroll:true});
        } catch (error) {
            status.textContent = error.message || "The kitchen couldn’t connect. Try again.";
        } finally {
            busy = false;
            play.disabled = false;
            renderSelection();
        }
    }
    play.addEventListener("click", () => request(token ? "start" : "state"));
    for (const button of controls) {
        button.addEventListener("click", () => {
            if (busy || !round || round.finished || deadline <= performance.now() || selected.length >= 4) return;
            selected.push(button.dataset.rushFood);
            renderSelection();
        });
    }
    clear.addEventListener("click", () => { selected = []; renderSelection(); });
    serve.addEventListener("click", () => {
        if (round && selected.length && deadline > performance.now()) {
            request("serve", {round_id:round.id, ticket:round.ticket, foods:selected.join(",")});
        }
    });

    setInterval(() => {
        if (!round || round.finished) return;
        const seconds = Math.max(0, Math.ceil((deadline - performance.now()) / 1000));
        clock.textContent = seconds + "s";
        fill.value = seconds;
        if (!seconds && !busy && performance.now() > resultRetryAt) {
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
            find("rush-order-label").textContent = active ? "Order #" + data.id + " · " + active : "";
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
        if (event.target.closest('[role="tab"]')) queueMicrotask(onArcade);
    });
    setInterval(refreshOrder, 4000);
    onArcade();
});
