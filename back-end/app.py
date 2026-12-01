"""Servidor HTTP, API e persistência do EstudaJá.

As rotas deste módulo entregam as páginas existentes e os dados que elas exibem.
O mapa de páginas, endpoints e configuração está em README.md nesta pasta.
"""

import argparse
import datetime
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

# Configuração e limites compartilhados pelas rotas do servidor.
ROOT = Path(__file__).resolve().parent
FRONTEND_ROOT = (ROOT.parent / 'front-isa e costa').resolve()
DB = Path(os.environ.get('ESTUDAJA_DB', str(ROOT / 'data' / 'estudaja.db')))
SECURE = os.environ.get('ESTUDAJA_HTTPS') == '1'
LOCK = threading.Lock()
ATTEMPTS = {}
SESSION_SECONDS = 12 * 60 * 60
MAX_REQUEST_BODY = 100_000
CONTENT_KINDS = {'video', 'material', 'activity', 'quiz', 'site'}
QUESTION_CONTENT_KINDS = {'activity', 'quiz'}


# Persistência: abre transações SQLite e prepara os dados iniciais exibidos no site.
@contextmanager
def database():
    """Abre uma conexão com commit automático e rollback em caso de erro."""
    db = sqlite3.connect(DB, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys = ON')
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

def password_hash(password, salt=None):
    """Deriva um hash PBKDF2 com salt aleatório para armazenar senhas."""
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt.encode('utf-8'), 600000).hex()
    return salt + ':' + digest

def password_ok(password, encoded):
    """Compara a senha informada com o hash armazenado em tempo constante."""
    try:
        salt, digest = encoded.split(':', 1)
    except (AttributeError, ValueError):
        return False
    if not salt or not digest:
        return False
    return hmac.compare_digest(password_hash(password, salt), encoded)

def quiz_xp(correct_count, question_count):
    """Calcula XP por conclusão do quiz, acertos e nota perfeita."""
    perfect = question_count > 0 and correct_count == question_count
    return 5 + correct_count * 10 + (15 if perfect else 0)

def initialize():
    """Cria as tabelas e insere o conteúdo de demonstração apenas uma vez."""
    DB.parent.mkdir(parents=True, exist_ok=True)
    with database() as db:
        db.executescript('''
        CREATE TABLE IF NOT EXISTS users (
          id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL UNIQUE,
          password TEXT NOT NULL, admin INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS sessions (
          token TEXT PRIMARY KEY, user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
          csrf TEXT NOT NULL, expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS content (
          id INTEGER PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL,
          subject TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
          url TEXT NOT NULL DEFAULT '', image TEXT NOT NULL DEFAULT '',
          teacher TEXT NOT NULL DEFAULT '', duration TEXT NOT NULL DEFAULT '',
          questions TEXT NOT NULL DEFAULT '[]');
        CREATE TABLE IF NOT EXISTS progress (
          user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
          content_id INTEGER REFERENCES content(id) ON DELETE CASCADE,
          score INTEGER NOT NULL DEFAULT 100, completed TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY(user_id,content_id));
        CREATE TABLE IF NOT EXISTS quiz_attempts (
          id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
          content_id INTEGER REFERENCES content(id) ON DELETE CASCADE,
          score INTEGER NOT NULL, question_count INTEGER NOT NULL,
          correct_count INTEGER NOT NULL, xp INTEGER NOT NULL,
          completed TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS plans (
          id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
          title TEXT NOT NULL, day TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        ''')
        if not db.execute("SELECT 1 FROM settings WHERE key='seeded'").fetchone():
            rows = [
                ('video','Introdução à álgebra','Matemática','Aprenda a encontrar o valor de uma incógnita.','','','Prof. João Silva','12:30',[]),
                ('video','Civilizações antigas','História','Uma viagem pelas primeiras civilizações.','','','Prof.ª Ana Moreira','15:45',[]),
                ('video','Gramática básica','Português','Construa uma base para escrever melhor.','','','Prof.ª Carla Souza','10:50',[]),
                ('material','Seu primeiro guia de álgebra','Matemática','Em uma equação, os dois lados precisam permanecer iguais. Em x + 3 = 7, subtraia 3 dos dois lados: x = 4.','','','','5 min',[]),
                ('material','Como organizar seus estudos','Geral','Escolha uma matéria, estude por 25 minutos e faça uma pausa de 5 minutos. Termine escrevendo o que aprendeu.','','','','3 min',[]),
                ('activity','Lista de exercícios de álgebra I','Matemática','Pratique equações e operações básicas.','','','Prof. João Silva','',[
                  {'prompt':'Qual é o valor de x em x + 3 = 7?','options':['3','4','7','10'],'answer':1},
                  {'prompt':'Quanto é 3 × (2 + 4)?','options':['10','12','18','24'],'answer':2}]),
                ('activity','Civilizações antigas','História','Relembre o que você aprendeu.','','','Prof.ª Ana Moreira','',[
                  {'prompt':'Qual civilização construiu as pirâmides de Gizé?','options':['Egípcia','Romana','Inca'],'answer':0}]),
                ('quiz','Desafio de português','Português','Teste seus conhecimentos.','','','','',[
                  {'prompt':'Qual destas palavras é um verbo?','options':['Casa','Estudar','Bonito'],'answer':1}]),
            ]
            for row in rows:
                db.execute('INSERT INTO content(kind,title,subject,description,url,image,teacher,duration,questions) VALUES(?,?,?,?,?,?,?,?,?)', (*row[:-1],json.dumps(row[-1],ensure_ascii=False)))
            db.execute("INSERT INTO settings VALUES('seeded','1')")

        # Catálogo complementar versionado: atualiza também bancos já existentes.
        if not db.execute("SELECT 1 FROM settings WHERE key='catalog_seeded_v2'").fetchone():
            lessons = [
                ('video', 'Frações na prática', 'Matemática',
                 'Aprenda a comparar e ordenar frações com exemplos visuais.',
                 'https://www.youtube.com/watch?v=qtPyiKPfZNk', '',
                 'Khan Academy Brasil', 'Aula em vídeo', []),
                ('video', 'Como identificar os verbos', 'Português',
                 'Revise o papel dos verbos e aprenda a reconhecê-los nas frases.',
                 'https://www.youtube.com/watch?v=DH9MExJNpoI', '',
                 'Khan Academy Brasil', 'Aula em vídeo', []),
                ('video', 'Jesuítas no Brasil Colonial', 'História',
                 'Conheça a atuação dos jesuítas e seu contexto no período colonial.',
                 'https://www.youtube.com/watch?v=Jf8cphxETG0', '',
                 'Brasil Escola', 'Aula em vídeo', []),
                ('video', 'Ecossistemas: fatores bióticos e abióticos', 'Biologia',
                 'Entenda como os seres vivos interagem entre si e com o ambiente.',
                 'https://www.youtube.com/watch?v=VO0z1u7YPxA', '',
                 'Biologia com Samuel Cunha', 'Aula em vídeo', []),
                ('video', 'O que compõe o Sistema Solar?', 'Ciências',
                 'Conheça o Sol, os planetas e outros corpos que formam o Sistema Solar.',
                 'https://www.youtube.com/watch?v=6hhXPoZ3N28', '',
                 'Prof.ª Nádja Sicleide', 'Aula em vídeo', []),
                ('video', 'Continentes do mundo', 'Geografia',
                 'Localize os continentes e conheça características geográficas de cada um.',
                 'https://www.youtube.com/watch?v=SFUq4LJ0hBU', '',
                 'Brasil Escola', 'Aula em vídeo', []),
            ]
            quizzes = [
                ('quiz', 'Desafio de frações', 'Matemática',
                 'Pratique frações equivalentes, comparação e operações básicas.', [
                    {'prompt': 'Qual fração é equivalente a 1/2?', 'options': ['2/4', '2/3', '3/5'], 'answer': 0},
                    {'prompt': 'Qual é maior: 3/4 ou 1/2?', 'options': ['1/2', '3/4', 'São iguais'], 'answer': 1},
                    {'prompt': 'Quanto é 1/4 + 2/4?', 'options': ['3/4', '3/8', '2/4'], 'answer': 0},
                 ]),
                ('quiz', 'Desafio de verbos', 'Português',
                 'Identifique verbos e reconheça tempo e pessoa nas frases.', [
                    {'prompt': 'Qual palavra é um verbo?', 'options': ['Janela', 'Correr', 'Azul'], 'answer': 1},
                    {'prompt': 'Na frase “Nós estudamos”, o verbo está em qual tempo?', 'options': ['Passado', 'Presente', 'Futuro'], 'answer': 1},
                    {'prompt': 'Qual é o infinitivo de “escreveu”?', 'options': ['Escrita', 'Escrever', 'Escrevendo'], 'answer': 1},
                 ]),
                ('quiz', 'Desafio de Brasil Colônia', 'História',
                 'Revise acontecimentos e agentes do período colonial brasileiro.', [
                    {'prompt': 'Qual atividade marcou o início da colonização portuguesa?', 'options': ['Extração do pau-brasil', 'Produção de café', 'Indústria automobilística'], 'answer': 0},
                    {'prompt': 'Em qual século começou a colonização portuguesa do Brasil?', 'options': ['Século XV', 'Século XVI', 'Século XVIII'], 'answer': 1},
                    {'prompt': 'Qual produto teve grande importância nos engenhos coloniais?', 'options': ['Trigo', 'Cana-de-açúcar', 'Borracha'], 'answer': 1},
                 ]),
                ('quiz', 'Desafio de ecologia', 'Biologia',
                 'Confira seus conhecimentos sobre ecossistemas e relações ecológicas.', [
                    {'prompt': 'Qual exemplo é um fator biótico?', 'options': ['Uma árvore', 'A luz solar', 'A temperatura'], 'answer': 0},
                    {'prompt': 'Organismos que produzem o próprio alimento são chamados de:', 'options': ['Consumidores', 'Produtores', 'Decompositores'], 'answer': 1},
                    {'prompt': 'Qual é o papel dos decompositores?', 'options': ['Reciclar matéria orgânica', 'Produzir luz', 'Impedir a fotossíntese'], 'answer': 0},
                 ]),
                ('quiz', 'Desafio do Sistema Solar', 'Ciências',
                 'Revise características do Sol, dos planetas e de suas órbitas.', [
                    {'prompt': 'Qual estrela está no centro do Sistema Solar?', 'options': ['Lua', 'Sol', 'Sirius'], 'answer': 1},
                    {'prompt': 'Quantos planetas existem no Sistema Solar?', 'options': ['7', '8', '9'], 'answer': 1},
                    {'prompt': 'Qual planeta é conhecido como planeta vermelho?', 'options': ['Marte', 'Vênus', 'Saturno'], 'answer': 0},
                 ]),
                ('quiz', 'Desafio dos continentes', 'Geografia',
                 'Pratique a identificação dos continentes e oceanos do planeta.', [
                    {'prompt': 'Em qual continente fica o Brasil?', 'options': ['América do Sul', 'Europa', 'África'], 'answer': 0},
                    {'prompt': 'Qual é o maior continente em área?', 'options': ['Ásia', 'Oceania', 'Europa'], 'answer': 0},
                    {'prompt': 'Qual oceano banha o litoral brasileiro?', 'options': ['Índico', 'Atlântico', 'Glacial Ártico'], 'answer': 1},
                 ]),
            ]
            for kind, title, subject, description, url, image, teacher, duration, questions in lessons:
                db.execute(
                    'INSERT INTO content(kind,title,subject,description,url,image,teacher,duration,questions) '
                    'VALUES(?,?,?,?,?,?,?,?,?)',
                    (kind, title, subject, description, url, image, teacher, duration,
                     json.dumps(questions, ensure_ascii=False)),
                )
            for kind, title, subject, description, questions in quizzes:
                db.execute(
                    'INSERT INTO content(kind,title,subject,description,questions) VALUES(?,?,?,?,?)',
                    (kind, title, subject, description, json.dumps(questions, ensure_ascii=False)),
                )
            db.execute("INSERT INTO settings VALUES('catalog_seeded_v2','1')")

        # Conteúdos usados pelo frontend completo; acrescentados sem recriar dados antigos.
        if not db.execute("SELECT 1 FROM settings WHERE key='front_content_seeded_v1'").fetchone():
            front_content = [
                ('activity', 'Lista de Exercícios de Álgebra I', 'Matemática', 'Expressões, funções, equações e porcentagem.', [
                    {'prompt': 'Se x = 3, quanto vale 2x + 5?', 'options': ['8', '9', '11', '12', '15'], 'answer': 2},
                    {'prompt': 'Se f(x) = 3x + 2, qual é o valor de f(4)?', 'options': ['10', '12', '13', '14', '16'], 'answer': 3},
                    {'prompt': 'Quais são as raízes de x² - 5x + 6 = 0?', 'options': ['2 e 3', '1 e 6', '-2 e -3', '0 e 6', '2 e 5'], 'answer': 0},
                    {'prompt': 'Se f(x) = 3x - 1, quanto vale f(2)?', 'options': ['5', '4', '3', '2', '1'], 'answer': 0},
                    {'prompt': 'A função f(x) = -2x + 5 é:', 'options': ['Crescente', 'Constante', 'Decrescente', 'Quadrática', 'Sem raiz'], 'answer': 2},
                    {'prompt': 'Qual par (x, y) resolve x + y = 10 e x - y = 2?', 'options': ['(4, 6)', '(5, 5)', '(6, 4)', '(8, 2)', '(10, 2)'], 'answer': 2},
                    {'prompt': 'Quanto é 20% de R$ 175,00?', 'options': ['R$ 20,00', 'R$ 25,00', 'R$ 30,00', 'R$ 35,00', 'R$ 40,00'], 'answer': 3},
                    {'prompt': 'Qual é a fatoração de x² - 16?', 'options': ['(x - 8)(x + 2)', '(x - 4)²', '(x - 4)(x + 4)', '(x + 16)(x - 1)', '(x - 2)(x + 8)'], 'answer': 2},
                ]),
                ('activity', 'Atividade: Civilizações Antigas', 'História', 'Egito Antigo e Mesopotâmia.', [
                    {'prompt': 'Qual rio favoreceu a agricultura no Egito Antigo?', 'options': ['Rio Nilo', 'Rio Danúbio', 'Rio Tâmisa', 'Rio Sena', 'Rio Tigre'], 'answer': 0},
                    {'prompt': 'Entre quais rios ficava a Mesopotâmia?', 'options': ['Nilo e Jordão', 'Tigre e Eufrates', 'Indo e Ganges', 'Tâmisa e Sena', 'Danúbio e Reno'], 'answer': 1},
                    {'prompt': 'Como é chamada a escrita mesopotâmica feita em placas de argila com sinais em forma de cunha?', 'options': ['Hieroglífica', 'Latina', 'Cuneiforme', 'Gótica', 'Alfabética'], 'answer': 2},
                    {'prompt': 'Qual era o título do governante do Egito Antigo?', 'options': ['Cônsul', 'Faraó', 'Senador', 'Imperador romano', 'Arconte'], 'answer': 1},
                    {'prompt': 'Qual era uma das principais funções das pirâmides egípcias?', 'options': ['Servir como túmulos reais', 'Armazenar navios', 'Proteger plantações', 'Ser um mercado', 'Marcar fronteiras marítimas'], 'answer': 0},
                ]),
                ('activity', 'Questões de Gramática Básica', 'Português', 'Classes de palavras, concordância e pontuação.', [
                    {'prompt': 'Na frase “A menina leu um livro”, qual alternativa é um substantivo?', 'options': ['menina', 'leu', 'rapidamente', 'bonito', 'para'], 'answer': 0},
                    {'prompt': 'Qual palavra é um verbo no infinitivo?', 'options': ['cadeira', 'correr', 'azul', 'ontem', 'feliz'], 'answer': 1},
                    {'prompt': 'Em “O aluno dedicado estudou”, qual palavra é um adjetivo?', 'options': ['aluno', 'estudou', 'dedicado', 'o', 'ontem'], 'answer': 2},
                    {'prompt': 'Qual frase apresenta concordância verbal adequada?', 'options': ['As menina estudam cedo.', 'As meninas estudam cedo.', 'A meninas estuda cedo.', 'As meninas estuda cedo.', 'Meninas estuda cedo.'], 'answer': 1},
                    {'prompt': 'Qual pronome completa “Marina levou o caderno. ___ estudou na biblioteca.”?', 'options': ['Ela', 'Nós', 'Eles', 'Vós', 'Tu'], 'answer': 0},
                    {'prompt': 'Qual sinal encerra uma pergunta direta?', 'options': ['Ponto final', 'Ponto de interrogação', 'Vírgula', 'Dois-pontos', 'Ponto e vírgula'], 'answer': 1},
                    {'prompt': 'Na frase “O gato dormiu”, qual palavra é artigo?', 'options': ['gato', 'O', 'dormiu', 'nenhuma', 'A frase não tem artigo'], 'answer': 1},
                ]),
                ('quiz', 'Frações', 'Matemática', 'Frações equivalentes, comparação e operações.', [
                    {'prompt': 'Qual fração é equivalente a 1/2?', 'options': ['2/4', '2/3', '3/5'], 'answer': 0},
                    {'prompt': 'Qual é maior: 3/4 ou 1/2?', 'options': ['1/2', '3/4', 'São iguais'], 'answer': 1},
                    {'prompt': 'Quanto é 1/4 + 1/4?', 'options': ['1/2', '2/8', '1/4'], 'answer': 0},
                    {'prompt': 'Qual é a forma simplificada de 2/6?', 'options': ['1/3', '1/2', '2/3'], 'answer': 0},
                ]),
                ('quiz', 'Interpretação de texto', 'Português', 'Leitura e compreensão de informações explícitas.', [
                    {'prompt': '“No sábado, Luiza levou um livro ao parque. Enquanto esperava a irmã, leu três capítulos.” Onde Luiza estava?', 'options': ['Na escola', 'No parque', 'Em casa'], 'answer': 1},
                    {'prompt': 'Por que Luiza leu os capítulos?', 'options': ['Enquanto esperava a irmã', 'Durante a aula', 'Antes de dormir'], 'answer': 0},
                    {'prompt': 'Qual informação aparece no texto?', 'options': ['Luiza terminou o livro', 'Luiza leu três capítulos', 'A irmã levou o livro'], 'answer': 1},
                ]),
                ('quiz', 'Sistema Solar', 'Ciências', 'Sol, planetas e características do Sistema Solar.', [
                    {'prompt': 'Qual estrela está no centro do Sistema Solar?', 'options': ['Lua', 'Sol', 'Sirius'], 'answer': 1},
                    {'prompt': 'Quantos planetas existem no Sistema Solar?', 'options': ['7', '8', '9'], 'answer': 1},
                    {'prompt': 'Qual planeta é conhecido como planeta vermelho?', 'options': ['Marte', 'Vênus', 'Saturno'], 'answer': 0},
                    {'prompt': 'Qual é o planeta em que vivemos?', 'options': ['Terra', 'Júpiter', 'Mercúrio'], 'answer': 0},
                ]),
                ('quiz', 'Brasil Colônia', 'História', 'Colonização portuguesa e sociedade colonial.', [
                    {'prompt': 'Em que ano os portugueses chegaram ao território que hoje é o Brasil?', 'options': ['1500', '1600', '1822'], 'answer': 0},
                    {'prompt': 'Qual produto teve grande importância nos engenhos coloniais?', 'options': ['Cana-de-açúcar', 'Café', 'Borracha'], 'answer': 0},
                    {'prompt': 'Qual era uma função dos jesuítas na colônia?', 'options': ['Atuação missionária e educação religiosa', 'Administrar as minas de ouro', 'Comandar a frota portuguesa'], 'answer': 0},
                    {'prompt': 'Qual era a principal mão de obra forçada nos engenhos?', 'options': ['Pessoas africanas escravizadas', 'Trabalhadores assalariados europeus', 'Imigrantes asiáticos'], 'answer': 0},
                ]),
                ('quiz', 'Equações do 1º grau', 'Matemática', 'Resolução de equações lineares simples.', [
                    {'prompt': 'Resolva: 2x + 3 = 11.', 'options': ['x = 4', 'x = 7', 'x = 14'], 'answer': 0},
                    {'prompt': 'Resolva: 5x = 20.', 'options': ['x = 4', 'x = 5', 'x = 15'], 'answer': 0},
                    {'prompt': 'Resolva: x - 7 = 2.', 'options': ['x = 5', 'x = 9', 'x = 14'], 'answer': 1},
                    {'prompt': 'Resolva: x/3 = 5.', 'options': ['x = 8', 'x = 15', 'x = 2'], 'answer': 1},
                ]),
                ('quiz', 'Continentes e oceanos', 'Geografia', 'Continentes, oceanos e localização geográfica.', [
                    {'prompt': 'Em qual continente fica o Brasil?', 'options': ['América do Sul', 'Europa', 'África'], 'answer': 0},
                    {'prompt': 'Qual é o maior continente em área?', 'options': ['Ásia', 'Oceania', 'Europa'], 'answer': 0},
                    {'prompt': 'Qual oceano banha o litoral brasileiro?', 'options': ['Índico', 'Atlântico', 'Glacial Ártico'], 'answer': 1},
                    {'prompt': 'Qual continente fica ao sul da Europa, separado pelo mar Mediterrâneo?', 'options': ['África', 'América', 'Oceania'], 'answer': 0},
                ]),
                ('quiz', 'Geometria plana', 'Matemática', 'Áreas, perímetros e triângulos retângulos.', [
                    {'prompt': 'Qual é a área de um retângulo com base 6 cm e altura 4 cm?', 'options': ['10 cm²', '20 cm²', '24 cm²'], 'answer': 2},
                    {'prompt': 'Qual é o perímetro de um retângulo de lados 6 cm e 4 cm?', 'options': ['10 cm', '20 cm', '24 cm'], 'answer': 1},
                    {'prompt': 'Um triângulo retângulo tem catetos 3 e 4. Quanto mede a hipotenusa?', 'options': ['5', '6', '7'], 'answer': 0},
                    {'prompt': 'Qual é a área de um triângulo com base 10 cm e altura 6 cm?', 'options': ['30 cm²', '60 cm²', '16 cm²'], 'answer': 0},
                    {'prompt': 'Qual é o perímetro de um quadrado com lado de 5 cm?', 'options': ['10 cm', '20 cm', '25 cm'], 'answer': 1},
                ]),
                ('quiz', 'Função afim', 'Matemática', 'Substituição de valores, crescimento e raiz de funções.', [
                    {'prompt': 'Se f(x) = 2x + 1, quanto vale f(3)?', 'options': ['6', '7', '8'], 'answer': 1},
                    {'prompt': 'Em f(x) = 3x + 2, qual é o valor inicial f(0)?', 'options': ['0', '2', '3'], 'answer': 1},
                    {'prompt': 'A função f(x) = -2x + 5 é:', 'options': ['Crescente', 'Decrescente', 'Constante'], 'answer': 1},
                    {'prompt': 'Qual é a raiz de f(x) = x + 4?', 'options': ['-4', '0', '4'], 'answer': 0},
                    {'prompt': 'Qual é o formato do gráfico de uma função afim?', 'options': ['Uma reta', 'Uma circunferência', 'Uma parábola'], 'answer': 0},
                ]),
            ]
            for kind, title, subject, description, questions in front_content:
                db.execute(
                    'INSERT INTO content(kind,title,subject,description,questions) VALUES(?,?,?,?,?)',
                    (kind, title, subject, description, json.dumps(questions, ensure_ascii=False)),
                )
            db.execute("INSERT INTO settings VALUES('front_content_seeded_v1','1')")

        # Importa, uma única vez, os quizzes por disciplina do material complementar.
        if not db.execute("SELECT 1 FROM settings WHERE key='pdf_quizzes_seeded_v1'").fetchone():
            with (ROOT / 'quizzes_pdf.json').open(encoding='utf-8') as source:
                pdf_quizzes = json.load(source)
            for quiz in pdf_quizzes:
                db.execute(
                    'INSERT INTO content(kind,title,subject,description,questions) VALUES(?,?,?,?,?)',
                    ('quiz', quiz['title'], quiz['subject'], quiz['description'],
                     json.dumps(quiz['questions'], ensure_ascii=False)),
                )
            db.execute("INSERT INTO settings VALUES('pdf_quizzes_seeded_v1','1')")

        # Adiciona os quizzes ENEM por matéria sem duplicar dados em bancos existentes.
        if not db.execute("SELECT 1 FROM settings WHERE key='enem_quizzes_seeded_v1'").fetchone():
            with (ROOT / 'questoes_enem.json').open(encoding='utf-8') as source:
                enem_quizzes = json.load(source)
            for quiz in enem_quizzes:
                db.execute(
                    'INSERT INTO content(kind,title,subject,description,questions) VALUES(?,?,?,?,?)',
                    ('quiz', quiz['title'], quiz['subject'], quiz['description'],
                     json.dumps(quiz['questions'], ensure_ascii=False)),
                )
            db.execute("INSERT INTO settings VALUES('enem_quizzes_seeded_v1','1')")

        # Corrige links ausentes nas aulas do catálogo legado sem recriar conteúdos.
        if not db.execute("SELECT 1 FROM settings WHERE key='video_links_seeded_v1'").fetchone():
            db.execute(
                "UPDATE content SET url=? WHERE kind='video' AND lower(title)=lower(?) AND url=''",
                ('https://www.youtube.com/watch?v=jvdd8Cd_EKg', 'História Antiga: Mesopotâmia'),
            )
            db.execute(
                "UPDATE content SET url=? WHERE kind='video' AND lower(title)=lower(?) AND url=''",
                ('https://www.youtube.com/watch?v=WePSQtUzYvk', 'Gramática Básica'),
            )
            # Nomes usados pela primeira versão da base de demonstração.
            db.execute(
                "UPDATE content SET url=? WHERE kind='video' AND lower(title)=lower(?) AND url=''",
                ('https://www.youtube.com/watch?v=jvdd8Cd_EKg', 'Civilizações antigas'),
            )
            db.execute(
                "UPDATE content SET url=? WHERE kind='video' AND lower(title)=lower(?) AND url=''",
                ('https://www.youtube.com/watch?v=WePSQtUzYvk', 'Gramática básica'),
            )
            db.execute("INSERT INTO settings VALUES('video_links_seeded_v1','1')")

        # Converte conclusões antigas de quizzes em um saldo inicial de XP.
        if not db.execute("SELECT 1 FROM settings WHERE key='legacy_quiz_xp_seeded_v1'").fetchone():
            legacy_attempts = db.execute(
                "SELECT p.user_id,p.content_id,p.score,p.completed,c.questions "
                "FROM progress p JOIN content c ON c.id=p.content_id WHERE c.kind='quiz'"
            ).fetchall()
            for attempt in legacy_attempts:
                question_count = len(json.loads(attempt['questions']))
                if not question_count:
                    continue
                correct_count = round(question_count * attempt['score'] / 100)
                db.execute(
                    'INSERT INTO quiz_attempts(user_id,content_id,score,question_count,correct_count,xp,completed) '
                    'VALUES(?,?,?,?,?,?,?)',
                    (attempt['user_id'], attempt['content_id'], attempt['score'], question_count,
                     correct_count, quiz_xp(correct_count, question_count), attempt['completed']),
                )
            db.execute("INSERT INTO settings VALUES('legacy_quiz_xp_seeded_v1','1')")

# Validação de entrada: protege formulários e operações administrativas da API.
def valid_url(value):
    """Aceita somente URLs HTTPS sem credenciais embutidas."""
    if not value:
        return True
    try:
        p = urlsplit(value)
        return p.scheme == 'https' and bool(p.hostname) and not p.username and not p.password
    except ValueError:
        return False

def request_id(data):
    """Valida um identificador positivo recebido em uma operação da API."""
    value = data.get('id')
    if type(value) is not int or value < 1:
        raise ValueError('Identificador inválido.')
    return value

def validate_content(data):
    """Normaliza e valida conteúdo antes de salvá-lo no catálogo do site."""
    result = {}
    for key, limit in [('kind',20),('title',160),('subject',60),('description',10000),('url',2000),('image',2000),('teacher',100),('duration',30)]:
        value = data.get(key, '')
        if not isinstance(value,str) or len(value)>limit:
            raise ValueError('Campo inválido: ' + key)
        result[key] = value.strip()
    if result['kind'] not in CONTENT_KINDS or not result['title'] or not result['subject']:
        raise ValueError('Informe tipo, título e matéria.')
    if not valid_url(result['url']) or not valid_url(result['image']):
        raise ValueError('Use links completos começando com https://.')
    questions = data.get('questions',[])
    if not isinstance(questions,list) or len(questions)>50:
        raise ValueError('Use uma lista com até 50 questões.')
    cleaned_questions = []
    for question in questions:
        if not isinstance(question,dict) or not isinstance(question.get('prompt'),str) or not isinstance(question.get('options'),list) or type(question.get('answer')) is not int:
            raise ValueError('Cada questão precisa de enunciado, 2 a 6 alternativas e índice da resposta correta.')
        prompt = question['prompt'].strip()
        options = [option.strip() if isinstance(option,str) else None for option in question['options']]
        answer = question['answer']
        if not 1 <= len(prompt) <= 1000 or not 2 <= len(options) <= 6 or not all(option is not None and 1 <= len(option) <= 500 for option in options) or not 0 <= answer < len(options):
            raise ValueError('Cada questão precisa de enunciado, 2 a 6 alternativas e índice da resposta correta.')
        cleaned_questions.append({'prompt':prompt,'options':options,'answer':answer})
    if result['kind'] in QUESTION_CONTENT_KINDS and not cleaned_questions:
        raise ValueError('Adicione pelo menos uma questão.')
    if result['kind'] not in QUESTION_CONTENT_KINDS and cleaned_questions:
        raise ValueError('Apenas atividades e quizzes podem ter questões.')
    result['questions'] = json.dumps(cleaned_questions,ensure_ascii=False)
    return result

# Transporte HTTP: entrega páginas, aplica cabeçalhos e autentica chamadas à API.
class Handler(BaseHTTPRequestHandler):
    """Implementa as rotas HTTP usadas pelas páginas do EstudaJá."""

    server_version = 'EstudaJa'

    def log_message(self, fmt, *args):
        # Evita registrar dados enviados, tokens ou senhas.
        pass

    def respond(self,status,data=None,raw=None,mime='application/json; charset=utf-8',cookie=None,referrer_policy='no-referrer'):
        """Envia uma resposta JSON ou arquivo estático com cabeçalhos de segurança."""
        body = raw if raw is not None else json.dumps(data,ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type',mime)
        self.send_header('Content-Length',str(len(body)))
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Referrer-Policy',referrer_policy)
        self.send_header('X-Frame-Options','DENY')
        self.send_header('Cache-Control','no-store')
        # As páginas do frontend existente usam estilos e pequenos scripts inline.
        self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; img-src 'self' https: data:; frame-src https://www.youtube-nocookie.com https://player.vimeo.com; media-src 'self' https:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        if cookie:
            self.send_header('Set-Cookie',cookie)
        self.end_headers()
        self.wfile.write(body)

    def session(self):
        """Localiza e valida a sessão vinculada ao cookie do navegador."""
        c = cookies.SimpleCookie()
        try:
            c.load(self.headers.get('Cookie',''))
        except cookies.CookieError:
            return None
        token = c.get('estudaja_session')
        if not token:
            return None
        with database() as db:
            now = time.time()
            db.execute('DELETE FROM sessions WHERE expires<=?',(now,))
            return db.execute('SELECT sessions.*, users.name,users.email,users.admin FROM sessions JOIN users ON users.id=sessions.user_id WHERE token=? AND expires>?',(hashlib.sha256(token.value.encode('utf-8')).hexdigest(),now)).fetchone()

    def do_GET(self):
        """Despacha GETs sem deixar erros internos vazarem para o navegador."""
        try:
            self.get()
        except (BrokenPipeError,ConnectionResetError):
            pass
        except Exception:
            self.respond(500,{'error':'Não foi possível carregar os dados.'})

    def get(self):
        """Entrega páginas do site ou dados de conta, catálogo, progresso e planos."""
        path = urlsplit(self.path).path
        frontend_mode = path == '/app' or path.startswith('/app/')
        if path in ['/', '/app', '/app/']:
            path = '/app/login.html'
            frontend_mode = True
        elif not frontend_mode:
            frontend_candidate = (FRONTEND_ROOT / unquote(path.lstrip('/'))).resolve()
            frontend_mode = frontend_candidate.is_file() and FRONTEND_ROOT in frontend_candidate.parents
        # Páginas: o servidor entrega o frontend na mesma origem da API para que
        # login, cookies e chamadas funcionem nos caminhos da raiz e de /app.
        static_root = FRONTEND_ROOT if frontend_mode else (ROOT / 'static').resolve()
        relative_path = path[len('/app/'):] if path.startswith('/app/') else path.lstrip('/')
        candidate = (static_root / unquote(relative_path)).resolve()
        if candidate.is_file() and static_root in candidate.parents:
            mimes = {
                '.css': 'text/css; charset=utf-8', '.html': 'text/html; charset=utf-8',
                '.js': 'text/javascript; charset=utf-8', '.svg': 'image/svg+xml',
                '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
                '.webp': 'image/webp', '.ico': 'image/x-icon',
            }
            raw = candidate.read_bytes()
            mime = mimes.get(candidate.suffix.lower(), 'application/octet-stream')
            if candidate.suffix.lower() == '.html' and not frontend_mode:
                # api.js integra as telas existentes sem reescrever o trabalho visual.
                if b'src="api.js"' not in raw and b'src="/api.js"' not in raw:
                    raw = raw.replace(b'</body>', b'<script src="/api.js" defer></script></body>')
            referrer_policy = 'strict-origin-when-cross-origin' if frontend_mode else 'no-referrer'
            return self.respond(200, raw=raw, mime=mime, referrer_policy=referrer_policy)
        session = self.session()
        if path == '/api/me':
            return self.respond(200,{'user':dict(id=session['user_id'],name=session['name'],email=session['email'],admin=bool(session['admin'])) if session else None,'csrf':session['csrf'] if session else None})
        if not session:
            return self.respond(401,{'error':'Entre na sua conta para continuar.'})
        with database() as db:
            if path == '/api/content':
                rows = [dict(x) for x in db.execute('SELECT * FROM content ORDER BY id')]
                for item in rows:
                    item['questions'] = json.loads(item['questions'])
                    if not session['admin']:
                        for q in item['questions']:
                            q.pop('answer',None)
                return self.respond(200,rows)
            if path == '/api/progress':
                return self.respond(200,[dict(x) for x in db.execute('SELECT content_id,score,completed FROM progress WHERE user_id=?',(session['user_id'],))])
            if path == '/api/plans':
                return self.respond(200,[dict(x) for x in db.execute('SELECT id,title,day,done FROM plans WHERE user_id=? ORDER BY day,id',(session['user_id'],))])
            if path == '/api/xp':
                attempts = [dict(x) for x in db.execute(
                    'SELECT content_id,score,question_count,correct_count,xp,completed '
                    'FROM quiz_attempts WHERE user_id=? ORDER BY completed,id',
                    (session['user_id'],),
                )]
                return self.respond(200,{'total_xp':sum(attempt['xp'] for attempt in attempts),'attempts':attempts})
        self.respond(404,{'error':'Página não encontrada.'})

    def do_POST(self):
        """Valida formato, tamanho e origem antes de despachar operações de escrita."""
        try:
            length = int(self.headers.get('Content-Length','0'))
            if not 0 < length <= MAX_REQUEST_BODY:
                return self.respond(413,{'error':'Dados ausentes ou muito grandes.'})
            if self.headers.get('Content-Type','').split(';')[0] != 'application/json':
                return self.respond(415,{'error':'Envie JSON.'})
            if self.headers.get('Sec-Fetch-Site') == 'cross-site':
                return self.respond(403,{'error':'Origem não permitida.'})
            origin = self.headers.get('Origin')
            if origin and urlsplit(origin).netloc != self.headers.get('Host'):
                return self.respond(403,{'error':'Origem não permitida.'})
            data = json.loads(self.rfile.read(length))
            if not isinstance(data,dict):
                raise ValueError('Formato inválido.')
            self.post(urlsplit(self.path).path,data)
        except (ValueError,TypeError,KeyError):
            self.respond(400,{'error':'Confira os dados informados.'})
        except sqlite3.IntegrityError:
            self.respond(409,{'error':'Não foi possível salvar. Verifique se o e-mail já está cadastrado.'})
        except (BrokenPipeError,ConnectionResetError):
            pass
        except Exception:
            self.respond(500,{'error':'Não foi possível concluir. Tente novamente.'})

    def post(self,path,data):
        """Executa autenticação, envio de respostas e alterações dos dados do site."""
        if path in ['/api/login','/api/register']:
            address = self.client_address[0]
            now = time.time()
            with LOCK:
                for key in list(ATTEMPTS):
                    if not ATTEMPTS[key] or ATTEMPTS[key][-1] < now-900:
                        del ATTEMPTS[key]
                attempts = [x for x in ATTEMPTS.get(address,[]) if x>now-900]
                if len(attempts)>=20:
                    return self.respond(429,{'error':'Muitas tentativas. Aguarde 15 minutos.'})
                ATTEMPTS[address] = attempts+[now]
            email,password = data.get('email',''),data.get('password','')
            minimum = 10 if path == '/api/register' else 1
            if not isinstance(email,str) or not isinstance(password,str) or len(email)>254 or not minimum<=len(password)<=128:
                return self.respond(400,{'error':'Use um e-mail válido e senha de 10 a 128 caracteres.' if minimum == 10 else 'Informe seu e-mail e sua senha.'})
            email = email.strip().lower()
            if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',email):
                return self.respond(400,{'error':'Informe um e-mail válido.'})
            with database() as db:
                if path.endswith('register'):
                    name = data.get('name','')
                    if not isinstance(name,str) or not 2<=len(name.strip())<=80:
                        return self.respond(400,{'error':'Informe seu nome (2 a 80 caracteres).'})
                    db.execute('INSERT INTO users(name,email,password) VALUES(?,?,?)',(name.strip(),email,password_hash(password)))
                user = db.execute('SELECT * FROM users WHERE email=?',(email,)).fetchone()
                # Mesmo custo de derivação para contas inexistentes.
                encoded = user['password'] if user else '0'*32+':'+'0'*64
                if not password_ok(password,encoded) or not user:
                    return self.respond(401,{'error':'E-mail ou senha incorretos.'})
                token,csrf = secrets.token_urlsafe(32),secrets.token_urlsafe(32)
                db.execute('DELETE FROM sessions WHERE expires<?',(now,))
                db.execute('INSERT INTO sessions VALUES(?,?,?,?)',(hashlib.sha256(token.encode('utf-8')).hexdigest(),user['id'],csrf,now+SESSION_SECONDS))
            # A transação acima já foi confirmada antes de informar sucesso.
            return self.respond(200,{'ok':True},cookie=f'estudaja_session={token}; HttpOnly; SameSite=Lax; Path=/; Max-Age={SESSION_SECONDS}'+('; Secure' if SECURE else ''))
        session = self.session()
        if not session:
            return self.respond(401,{'error':'Entre na sua conta para continuar.'})
        if not hmac.compare_digest(self.headers.get('X-CSRF-Token',''),session['csrf']):
            return self.respond(403,{'error':'Sessão inválida. Atualize a página.'})
        with database() as db:
            if path == '/api/logout':
                db.execute('DELETE FROM sessions WHERE token=?',(session['token'],))
                logout_cookie='estudaja_session=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0'+('; Secure' if SECURE else '')
            if path.startswith('/api/admin/'):
                if not session['admin']:
                    return self.respond(403,{'error':'Acesso exclusivo do administrador.'})
                if path == '/api/admin/delete':
                    content_id = request_id(data)
                    if db.execute('DELETE FROM content WHERE id=?',(content_id,)).rowcount != 1:
                        return self.respond(404,{'error':'Conteúdo não encontrado.'})
                elif path == '/api/admin/save':
                    try:
                        item = validate_content(data)
                    except ValueError as exc:
                        return self.respond(400,{'error':str(exc)})
                    if data.get('id') is not None:
                        content_id = request_id(data)
                        updated = db.execute('UPDATE content SET '+','.join(key+'=?' for key in item)+' WHERE id=?',(*item.values(),content_id))
                        if updated.rowcount != 1:
                            return self.respond(404,{'error':'Conteúdo não encontrado.'})
                        # Uma atividade alterada precisa ser resolvida novamente.
                        db.execute('DELETE FROM progress WHERE content_id=?',(content_id,))
                    else:
                        db.execute('INSERT INTO content('+','.join(item)+') VALUES('+','.join('?' for _ in item)+')',tuple(item.values()))
                else:
                    return self.respond(404,{'error':'Ação não encontrada.'})
            if path in ['/api/complete','/api/answer']:
                content_id = request_id(data)
                item = db.execute('SELECT * FROM content WHERE id=?',(content_id,)).fetchone()
                if not item:
                    return self.respond(404,{'error':'Conteúdo não encontrado.'})
                score = 100
                correct_count = 0
                question_count = 0
                xp_awarded = 0
                review = []
                if item['kind'] in QUESTION_CONTENT_KINDS:
                    if path != '/api/answer':
                        return self.respond(400,{'error':'Responda às questões primeiro.'})
                    questions = json.loads(item['questions'])
                    answers = data.get('answers')
                    if not questions or not isinstance(answers,list) or len(answers)!=len(questions) or any(type(answer) is not int or answer<0 or answer>=len(question['options']) for answer,question in zip(answers,questions)):
                        return self.respond(400,{'error':'Responda a todas as questões.'})
                    question_count = len(questions)
                    correct_count = sum(answer==question['answer'] for answer,question in zip(answers,questions))
                    score = round(100*correct_count/question_count)
                    review = [
                        {
                            'prompt': question['prompt'],
                            'options': question['options'],
                            'selected': selected,
                            'correct': question['answer'],
                        }
                        for question, selected in zip(questions, answers)
                    ]
                elif path != '/api/complete':
                    return self.respond(400,{'error':'Este conteúdo não possui questões.'})
                db.execute('INSERT INTO progress(user_id,content_id,score) VALUES(?,?,?) ON CONFLICT(user_id,content_id) DO UPDATE SET score=excluded.score,completed=CURRENT_TIMESTAMP',(session['user_id'],item['id'],score))
                saved_score = score
                total_xp = 0
                if item['kind'] == 'quiz':
                    xp_awarded = quiz_xp(correct_count, question_count)
                    db.execute(
                        'INSERT INTO quiz_attempts(user_id,content_id,score,question_count,correct_count,xp) '
                        'VALUES(?,?,?,?,?,?)',
                        (session['user_id'], item['id'], score, question_count, correct_count, xp_awarded),
                    )
                    total_xp = db.execute(
                        'SELECT COALESCE(SUM(xp),0) FROM quiz_attempts WHERE user_id=?',
                        (session['user_id'],),
                    ).fetchone()[0]
            if path == '/api/plans/save':
                title,day = data.get('title',''),data.get('day','')
                if not isinstance(title,str) or not isinstance(day,str) or not 1<=len(title.strip())<=160:
                    return self.respond(400,{'error':'Informe um título e uma data válidos.'})
                try:
                    datetime.date.fromisoformat(day)
                except ValueError:
                    return self.respond(400,{'error':'Informe uma data válida.'})
                db.execute('INSERT INTO plans(user_id,title,day) VALUES(?,?,?)',(session['user_id'],title.strip(),day))
            if path == '/api/plans/toggle':
                plan_id = request_id(data)
                if db.execute('UPDATE plans SET done=1-done WHERE id=? AND user_id=?',(plan_id,session['user_id'])).rowcount != 1:
                    return self.respond(404,{'error':'Planejamento não encontrado.'})
            if path == '/api/plans/delete':
                plan_id = request_id(data)
                if db.execute('DELETE FROM plans WHERE id=? AND user_id=?',(plan_id,session['user_id'])).rowcount != 1:
                    return self.respond(404,{'error':'Planejamento não encontrado.'})
        # Responde sucesso somente após o context manager confirmar a transação.
        if path == '/api/logout':
            return self.respond(200,{'ok':True},cookie=logout_cookie)
        if path.startswith('/api/admin/'):
            return self.respond(200,{'ok':True})
        if path in ['/api/complete','/api/answer']:
            return self.respond(200,{
                'score':saved_score,
                'xp_awarded':xp_awarded,
                'total_xp':total_xp,
                'review':review if item['kind'] == 'quiz' else [],
            })
        if path in ['/api/plans/save','/api/plans/toggle','/api/plans/delete']:
            return self.respond(200,{'ok':True})
        self.respond(404,{'error':'Ação não encontrada.'})

# Inicialização local: configura o servidor e oferece comandos de administração.
def main():
    """Inicia o site ou executa a criação e redefinição de contas administrativas."""
    parser = argparse.ArgumentParser(description='EstudaJá — plataforma de estudos')
    parser.add_argument('--port',type=int,default=8000)
    parser.add_argument('--host',default='127.0.0.1')
    parser.add_argument('--create-admin',action='store_true')
    parser.add_argument('--reset-password',action='store_true')
    args = parser.parse_args()
    initialize()
    if args.create_admin or args.reset_password:
        email = input('E-mail: ').strip().lower()
        if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',email):
            raise SystemExit('E-mail inválido.')
        password = getpass.getpass('Nova senha (10 a 128 caracteres): ')
        if not 10<=len(password)<=128 or password!=getpass.getpass('Confirme a senha: '):
            raise SystemExit('Senha inválida ou confirmação diferente.')
        with database() as db:
            user = db.execute('SELECT id FROM users WHERE email=?',(email,)).fetchone()
            if args.reset_password:
                if not user:
                    raise SystemExit('Conta não encontrada.')
                db.execute('UPDATE users SET password=? WHERE id=?',(password_hash(password),user['id']))
                db.execute('DELETE FROM sessions WHERE user_id=?',(user['id'],))
            elif user:
                db.execute('UPDATE users SET admin=1,password=? WHERE id=?',(password_hash(password),user['id']))
                db.execute('DELETE FROM sessions WHERE user_id=?',(user['id'],))
            else:
                db.execute('INSERT INTO users(name,email,password,admin) VALUES(?,?,?,1)',('Administrador',email,password_hash(password)))
        print('Conta atualizada com sucesso.')
        return
    server = ThreadingHTTPServer((args.host,args.port),Handler)
    print(f'EstudaJá disponível em http://{args.host}:{args.port} — Ctrl+C para encerrar.',flush=True)
    print(f'Frontend completo: http://{args.host}:{args.port}/app/login.html',flush=True)
    print(f'Banco de dados: {DB.resolve()}',flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

if __name__ == '__main__':
    main()
