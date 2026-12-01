(() => {
    'use strict';

    let currentUser = null;
    let csrfToken = '';

    async function requestApi(path, data) {
        const options = { credentials: 'same-origin', cache: 'no-store' };
        if (data !== undefined) {
            options.method = 'POST';
            options.headers = {
                'Content-Type': 'application/json',
                'X-CSRF-Token': csrfToken
            };
            options.body = JSON.stringify(data);
        }

        let response;
        try {
            response = await fetch('/api/' + path, options);
        } catch {
            throw new Error('Abra o Estuda Já pelo servidor Python em http://127.0.0.1:8000/app/.');
        }

        const contentType = response.headers.get('Content-Type') || '';
        if (!contentType.toLowerCase().includes('application/json')) {
            const pageOrigin = window.location.origin;
            const pagePort = window.location.port || (window.location.protocol === 'https:' ? '443' : '80');
            if (pagePort !== '8000') {
                throw new Error(`Esta página está aberta em ${pageOrigin}, que não está conectado ao backend. Inicie o Python e abra http://127.0.0.1:8000/app/login.html.`);
            }
            throw new Error('O backend respondeu uma página HTML em vez dos dados da API. Confira o terminal do Python e recarregue a página.');
        }

        let body;
        try {
            body = await response.json();
        } catch {
            throw new Error('O backend enviou JSON inválido. Confira o terminal do Python e tente novamente.');
        }
        if (!response.ok) throw new Error(body.error || 'Não foi possível concluir esta ação.');
        return body;
    }

    async function refreshSession() {
        const state = await requestApi('me');
        currentUser = state.user;
        csrfToken = state.csrf || '';
        updateNavigation();
        return currentUser;
    }

    function account() {
        return currentUser;
    }

    function session() {
        return currentUser;
    }

    async function login(data) {
        await requestApi('login', data);
        return refreshSession();
    }

    async function register(data) {
        await requestApi('register', data);
        return refreshSession();
    }

    async function saveAnswer(kind, title, answers) {
        if (!currentUser) await refreshSession();
        const content = await requestApi('content');
        const item = content.find(entry => entry.kind === kind && entry.title === title);
        if (!item) throw new Error('Este conteúdo ainda não está cadastrado no banco do servidor.');
        return requestApi('answer', { id: item.id, answers });
    }

    function saveActivityResult(title, answers) {
        return saveAnswer('activity', title, answers);
    }

    function saveQuizResult(title, answers) {
        return saveAnswer('quiz', title, answers);
    }

    async function saveQuizResultById(contentId, answers) {
        if (!currentUser) await refreshSession();
        return requestApi('answer', { id: contentId, answers });
    }

    function loadProgress() {
        return requestApi('progress');
    }

    function loadContent() {
        return requestApi('content');
    }

    function loadQuizXp() {
        return requestApi('xp');
    }

    function loadPlans() {
        return requestApi('plans');
    }

    function savePlan(title, day) {
        return requestApi('plans/save', { title, day });
    }

    function togglePlan(id) {
        return requestApi('plans/toggle', { id });
    }

    function deletePlan(id) {
        return requestApi('plans/delete', { id });
    }

    async function endSession() {
        try {
            await requestApi('logout', {});
            currentUser = null;
            window.location.href = 'sobre-nos.html';
        } catch (error) {
            window.alert(error.message);
        }
    }

    function firstName(name) {
        return name.trim().split(/\s+/)[0];
    }

    function updateHeroActions() {
        const actions = document.querySelector('.hero-botoes');
        if (!actions) return;

        const continueButton = actions.querySelector('a[href="cadastro.html"]');
        const loggedMessage = actions.querySelector('a[href="login.html"]');
        if (continueButton) {
            continueButton.href = 'materias.html';
            continueButton.textContent = 'Retorne aos estudos →';
        }
        if (loggedMessage) {
            loggedMessage.removeAttribute('href');
            loggedMessage.classList.add('botao-logado');
            loggedMessage.textContent = '✓ Você já está logado';
            loggedMessage.setAttribute('aria-disabled', 'true');
        }
    }

    function updateNavigation() {
        if (!currentUser) return;

        document.querySelectorAll('.botao-login').forEach(button => {
            button.textContent = `👤 Olá, ${firstName(currentUser.name)}`;
            button.href = 'materias.html';
            button.title = `Acessar a área de ${currentUser.name}`;
            button.setAttribute('aria-label', `Acessar a área de ${currentUser.name}`);

            const actions = button.closest('.acoes-publicas') || button.parentElement;
            if (!actions) return;
            const signup = actions.querySelector('a[href="cadastro.html"]');
            if (signup && actions.classList.contains('acoes-publicas')) signup.hidden = true;
            if (actions.querySelector('.botao-sair')) return;

            const logout = document.createElement('button');
            logout.type = 'button';
            logout.className = 'botao-sair';
            logout.textContent = 'Sair';
            logout.setAttribute('aria-label', 'Sair da conta');
            logout.addEventListener('click', endSession);
            button.insertAdjacentElement('afterend', logout);
        });

        updateHeroActions();
    }

    function animatePageChange(event) {
        const link = event.target.closest('a[href$=".html"]');
        if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || link.target) return;
        const destination = new URL(link.href, window.location.href);
        if (destination.origin !== window.location.origin || destination.pathname === window.location.pathname) return;
        event.preventDefault();
        document.body.classList.add('pagina-saindo');
        window.setTimeout(() => { window.location.href = destination.href; }, 180);
    }

    window.EstudaJaSession = Object.freeze({
        account,
        session,
        login,
        register,
        saveActivityResult,
        saveQuizResult,
        saveQuizResultById,
        loadProgress,
        loadContent,
        loadQuizXp,
        loadPlans,
        savePlan,
        togglePlan,
        deletePlan,
        endSession
    });

    document.addEventListener('DOMContentLoaded', () => {
        refreshSession().catch(() => { currentUser = null; });
    }, { once: true });
    document.addEventListener('click', animatePageChange);
})();
