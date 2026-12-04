import os
from functools import wraps

import psycopg
import re
import threading
from flask import (
    Flask,
    render_template,
    request,
    jsonify,
    redirect,
    url_for,
    session,
)
from werkzeug.security import generate_password_hash, check_password_hash


app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY")

if not app.secret_key:
    raise RuntimeError(
        "Не задан FLASK_SECRET_KEY. "
        "Сначала создай секретный ключ в терминале."
    )

# Cookie/session settings
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)


# =========================================
# ПОДКЛЮЧЕНИЕ К POSTGRESQL (RENDER)
# =========================================

DATABASE_URL = (
    os.environ.get("DATABASE_URL")
    or os.environ.get("RENDER_DATABASE_URL")
)

if not DATABASE_URL:
    raise RuntimeError(
        "Не задан DATABASE_URL. Добавь External Database URL "
        "в переменные окружения веб-сервиса Render."
    )


_DB_PREPARED = False
_DB_PREPARE_LOCK = threading.Lock()


def _prepare_postgres_compatibility(connection):
    """
    Создаёт схему dbo и простые представления с именами,
    совместимыми с исходными SQL-запросами StudyTest.
    Данные остаются в исходных таблицах public.
    """
    views = {
        "subjects": ('"Subjects"', [
            ("SubjectID", "subjectid"),
            ("SubjectName", "subjectname"),
            ("Description", "description"),
        ]),
        "users": ('"Users"', [
            ("UserID", "userid"),
            ("FullName", "fullname"),
            ("Login", "login"),
            ("PasswordHash", "passwordhash"),
            ("Role", "role"),
        ]),
        "tests": ('"Tests"', [
            ("TestID", "testid"),
            ("SubjectID", "subjectid"),
            ("TestName", "testname"),
            ("CreatedAt", "createdat"),
        ]),
        "questions": ('"Questions"', [
            ("QuestionID", "questionid"),
            ("SubjectID", "subjectid"),
            ("QuestionText", "questiontext"),
        ]),
        "testquestions": ('"TestQuestions"', [
            ("TestQuestionID", "testquestionid"),
            ("TestID", "testid"),
            ("QuestionID", "questionid"),
        ]),
        "answers": ('"Answers"', [
            ("AnswerID", "answerid"),
            ("QuestionID", "questionid"),
            ("AnswerText", "answertext"),
            ("IsCorrect", "iscorrect"),
        ]),
        "testresults": ('"TestResults"', [
            ("ResultID", "resultid"),
            ("UserID", "userid"),
            ("TestID", "testid"),
            ("Score", "score"),
            ("CompletedAt", "completedat"),
        ]),
    }

    with connection.cursor() as cursor:
        execute_compat(cursor, "CREATE SCHEMA IF NOT EXISTS dbo")
        for view_name, (table_name, columns) in views.items():
            select_columns = ", ".join(
                f'"{source}" AS {target}' for source, target in columns
            )
            execute_compat(
                cursor,
                f'CREATE OR REPLACE VIEW dbo.{view_name} AS '
                f'SELECT {select_columns} FROM public.{table_name}'
            )

        # Подробности попыток хранятся снимком, чтобы история не менялась
        # при последующем редактировании банка вопросов.
        execute_compat(cursor, """
            CREATE TABLE IF NOT EXISTS public."TestResultAnswers" (
                "DetailID" BIGSERIAL PRIMARY KEY,
                "ResultID" INTEGER NOT NULL
                    REFERENCES public."TestResults"("ResultID") ON DELETE CASCADE,
                "QuestionID" INTEGER NOT NULL,
                "QuestionText" TEXT NOT NULL,
                "SelectedAnswerID" INTEGER,
                "SelectedAnswerText" TEXT,
                "CorrectAnswerID" INTEGER,
                "CorrectAnswerText" TEXT NOT NULL,
                "IsCorrect" BOOLEAN NOT NULL
            )
        """)

        # После переноса явных ID синхронизируем identity-счётчики,
        # чтобы новые записи не получили уже занятые идентификаторы.
        for table, column in [
            ("Subjects", "SubjectID"),
            ("Users", "UserID"),
            ("Tests", "TestID"),
            ("Questions", "QuestionID"),
            ("TestQuestions", "TestQuestionID"),
            ("Answers", "AnswerID"),
            ("TestResults", "ResultID"),
        ]:
            execute_compat(
                cursor,
                f"""
                SELECT setval(
                    pg_get_serial_sequence('public."{table}"', '{column}'),
                    COALESCE(MAX("{column}"), 1),
                    COUNT(*) > 0
                )
                FROM public."{table}"
                """
            )
    connection.commit()


def get_db_connection():
    global _DB_PREPARED
    connection = psycopg.connect(DATABASE_URL, connect_timeout=15)
    try:
        if not _DB_PREPARED:
            with _DB_PREPARE_LOCK:
                if not _DB_PREPARED:
                    _prepare_postgres_compatibility(connection)
                    _DB_PREPARED = True
    except Exception:
        connection.close()
        raise
    return connection


def execute_compat(cursor, query, params=None):
    """Небольшой адаптер синтаксиса SQL Server для PostgreSQL."""
    sql = query.strip().rstrip(";")
    limit = None

    # SQL Server: SELECT TOP 10 ...
    match = re.search(r"\bSELECT\s+TOP\s+(\d+)\s+", sql, flags=re.IGNORECASE)
    if match:
        limit = int(match.group(1))
        sql = sql[:match.start()] + "SELECT " + sql[match.end():]

    sql = re.sub(
        r"\s+WITH\s*\(\s*UPDLOCK\s*,\s*HOLDLOCK\s*\)",
        "",
        sql,
        flags=re.IGNORECASE,
    )
    sql = re.sub(
        r"\bSYSDATETIME\s*\(\s*\)",
        "CURRENT_TIMESTAMP",
        sql,
        flags=re.IGNORECASE,
    )
    sql = re.sub(
        r"\bIsCorrect\s*=\s*1\b",
        "IsCorrect IS TRUE",
        sql,
        flags=re.IGNORECASE,
    )
    sql = sql.replace("?", "%s")

    if limit is not None:
        sql += f" LIMIT {limit}"

    return cursor.execute(sql, params)


def fetch_leaderboard(cursor, limit=None):
    """Возвращает рейтинг учеников, рассчитанный по результатам тестов."""
    top_clause = ""
    if limit is not None:
        safe_limit = max(1, int(limit))
        top_clause = f"TOP {safe_limit} "

    execute_compat(cursor, f"""
        WITH ResultTotals AS (
            SELECT
                tr.ResultID,
                tr.UserID,
                tr.Score,
                tr.CompletedAt,
                COUNT(tq.QuestionID) AS TotalQuestions
            FROM dbo.TestResults AS tr
            LEFT JOIN dbo.TestQuestions AS tq
                ON tq.TestID = tr.TestID
            GROUP BY
                tr.ResultID,
                tr.UserID,
                tr.Score,
                tr.CompletedAt
        ),
        StudentStats AS (
            SELECT
                u.UserID,
                u.FullName,
                u.Login,
                COUNT(rt.ResultID) AS TestsCompleted,
                COALESCE(SUM(rt.Score), 0) AS TotalScore,
                COALESCE(SUM(rt.TotalQuestions), 0) AS TotalQuestions,
                CASE
                    WHEN COALESCE(SUM(rt.TotalQuestions), 0) = 0 THEN 0
                    ELSE CAST(
                        100.0 * SUM(rt.Score) / SUM(rt.TotalQuestions)
                        AS decimal(5, 1)
                    )
                END AS AveragePercent
            FROM dbo.Users AS u
            LEFT JOIN ResultTotals AS rt ON rt.UserID = u.UserID
            WHERE u.Role = 'student'
            GROUP BY u.UserID, u.FullName, u.Login
        ),
        RankedStudents AS (
            SELECT
                ROW_NUMBER() OVER (
                    ORDER BY
                        TotalScore DESC,
                        AveragePercent DESC,
                        TestsCompleted DESC,
                        UserID ASC
                ) AS Place,
                UserID,
                FullName,
                Login,
                TestsCompleted,
                TotalScore,
                TotalQuestions,
                AveragePercent
            FROM StudentStats
        )
        SELECT {top_clause}
            Place,
            UserID,
            FullName,
            Login,
            TestsCompleted,
            TotalScore,
            TotalQuestions,
            AveragePercent
        FROM RankedStudents
        ORDER BY Place
    """)

    return [
        {
            "place": row[0],
            "user_id": row[1],
            "full_name": row[2],
            "login": row[3],
            "tests_completed": row[4],
            "total_score": row[5],
            "total_questions": row[6],
            "average_percent": float(row[7]),
        }
        for row in cursor.fetchall()
    ]


def admin_required(function):
    """Защищает административные маршруты проверкой роли на сервере."""
    @wraps(function)
    def decorated(*args, **kwargs):
        if session.get("role") != "admin":
            if request.is_json or request.path.startswith("/admin/"):
                return jsonify({"error": "Недостаточно прав доступа"}), 403
            return redirect(url_for("profile", error="Доступ запрещён"))
        return function(*args, **kwargs)
    return decorated


def json_error(message, status=400):
    return jsonify({"error": message}), status


def get_admin_overview():
    """Данные для сводки в административном кабинете."""
    connection = get_db_connection()
    try:
        cursor = connection.cursor()

        execute_compat(cursor, "SELECT COUNT(*) FROM dbo.Users")
        users_count = cursor.fetchone()[0]

        execute_compat(cursor, "SELECT COUNT(*) FROM dbo.Tests")
        tests_count = cursor.fetchone()[0]

        execute_compat(cursor, "SELECT COUNT(*) FROM dbo.Questions")
        questions_count = cursor.fetchone()[0]

        execute_compat(cursor, "SELECT COUNT(*) FROM dbo.TestResults")
        results_count = cursor.fetchone()[0]

        execute_compat(cursor, """
            SELECT TOP 10
                tr.ResultID,
                u.FullName,
                t.TestName,
                tr.Score,
                tr.CompletedAt
            FROM dbo.TestResults AS tr
            INNER JOIN dbo.Users AS u ON u.UserID = tr.UserID
            INNER JOIN dbo.Tests AS t ON t.TestID = tr.TestID
            ORDER BY tr.CompletedAt DESC, tr.ResultID DESC
        """)
        recent_results = [
            {
                "id": row[0],
                "full_name": row[1],
                "test_name": row[2],
                "score": row[3],
                "completed_at": row[4],
            }
            for row in cursor.fetchall()
        ]

        execute_compat(cursor, """
            SELECT
                s.SubjectID,
                s.SubjectName,
                COUNT(DISTINCT t.TestID) AS TestsCount,
                COUNT(DISTINCT q.QuestionID) AS QuestionsCount
            FROM dbo.Subjects AS s
            LEFT JOIN dbo.Tests AS t ON t.SubjectID = s.SubjectID
            LEFT JOIN dbo.Questions AS q ON q.SubjectID = s.SubjectID
            GROUP BY s.SubjectID, s.SubjectName
            ORDER BY s.SubjectID
        """)
        subjects = [
            {
                "id": row[0],
                "name": row[1],
                "tests_count": row[2],
                "questions_count": row[3],
            }
            for row in cursor.fetchall()
        ]

        return {
            "users_count": users_count,
            "tests_count": tests_count,
            "questions_count": questions_count,
            "results_count": results_count,
            "recent_results": recent_results,
            "subjects": subjects,
        }
    finally:
        connection.close()


# =========================================
# НАСТРОЙКИ КАТЕГОРИЙ
# ID соответствуют таблице Subjects
# =========================================

CATEGORY_SETTINGS = {
    "grammar": {
        "subject_id": 1,
        "title": "Грамматика",
        "label": "GRAMMAR",
        "description": (
            "Изучай грамматические правила английского языка, "
            "разбирайся во временах и проверяй свои знания на практике."
        ),
    },
    "vocabulary": {
        "subject_id": 2,
        "title": "Лексика",
        "label": "VOCABULARY",
        "description": (
            "Расширяй словарный запас, изучай значения "
            "английских слов и закрепляй их в контексте."
        ),
    },
    "reading": {
        "subject_id": 3,
        "title": "Чтение",
        "label": "READING",
        "description": (
            "Работай с английскими текстами, учись находить "
            "главную мысль и понимать детали прочитанного."
        ),
    },
    "it-english": {
        "subject_id": 4,
        "title": "Английский для IT",
        "label": "IT ENGLISH",
        "description": (
            "Изучай профессиональный английский для "
            "информационных технологий, программирования "
            "и технической коммуникации."
        ),
    },
}


# =========================================
# ОПИСАНИЯ ТЕСТОВ
# =========================================

TEST_DESCRIPTIONS = {
    1: ("ENGLISH GRAMMAR", "Настоящее простое время: правила, употребление и практика."),
    2: ("ENGLISH GRAMMAR", "Научись правильно использовать прошедшее простое время."),
    3: ("ENGLISH GRAMMAR", "Проверь знания способов выражения будущего времени."),
    4: ("ENGLISH GRAMMAR", "Разберись с употреблением Present Perfect."),
    5: ("ENGLISH GRAMMAR", "Смешанные задания для комплексной проверки грамматики."),
    6: ("ENGLISH WORDS", "Повседневные слова и выражения английского языка."),
    7: ("ENGLISH WORDS", "Образование новых слов и изменение их форм."),
    8: ("ENGLISH WORDS", "Синонимы, антонимы и близкие по смыслу слова."),
    9: ("ENGLISH WORDS", "Популярные фразовые глаголы и их значения."),
    10: ("READING PRACTICE", "Небольшие тексты и задания на понимание прочитанного."),
    11: ("READING PRACTICE", "Тексты о технологиях и информационных системах."),
    12: ("PROFESSIONAL ENGLISH", "Основные термины программирования на английском языке."),
    13: ("PROFESSIONAL ENGLISH", "Лексика разработки программного обеспечения."),
    14: ("PROFESSIONAL ENGLISH", "Английские термины баз данных и SQL."),
    15: ("PROFESSIONAL ENGLISH", "Техническая лексика компьютерных сетей."),
    16: ("PROFESSIONAL ENGLISH", "Чтение и понимание технической документации."),
    17: ("PROFESSIONAL ENGLISH", "Английский для общения в IT-командах."),
}


# =========================================
# ПОЛУЧЕНИЕ ТЕСТОВ ИЗ БАЗЫ ДАННЫХ
# =========================================

def get_tests_by_subject(subject_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        execute_compat(cursor, """
            SELECT
                t.TestID,
                t.TestName,
                COUNT(tq.QuestionID) AS QuestionCount
            FROM dbo.Tests AS t
            LEFT JOIN dbo.TestQuestions AS tq
                ON t.TestID = tq.TestID
            WHERE t.SubjectID = ?
            GROUP BY t.TestID, t.TestName
            ORDER BY t.TestID
        """, (subject_id,))

        tests_list = []
        for row in cursor.fetchall():
            test_id, test_name, question_count = row
            caption, description = TEST_DESCRIPTIONS.get(
                test_id, ("ENGLISH PRACTICE", "")
            )
            question_label = (
                "Текст и задания" if test_id in (10, 11)
                else f"{question_count} вопросов"
            )
            tests_list.append({
                "id": test_id,
                "title": test_name,
                "caption": caption,
                "description": description,
                "question_label": question_label,
                "question_count": question_count,
            })
        return tests_list
    finally:
        connection.close()


# =========================================
# ПОЛУЧЕНИЕ ВОПРОСОВ И ОТВЕТОВ ИЗ БД
# =========================================

def get_test_questions(test_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        execute_compat(cursor, """
            SELECT
                q.QuestionID,
                q.QuestionText,
                a.AnswerID,
                a.AnswerText
            FROM dbo.TestQuestions AS tq
            INNER JOIN dbo.Questions AS q
                ON tq.QuestionID = q.QuestionID
            INNER JOIN dbo.Answers AS a
                ON q.QuestionID = a.QuestionID
            WHERE tq.TestID = ?
            ORDER BY q.QuestionID, a.AnswerID
        """, (test_id,))

        questions = {}
        for row in cursor.fetchall():
            question_id = row[0]
            if question_id not in questions:
                questions[question_id] = {
                    "id": question_id,
                    "text": row[1],
                    "answers": [],
                }
            questions[question_id]["answers"].append({
                "id": row[2],
                "text": row[3],
            })
        return list(questions.values())
    finally:
        connection.close()


# =========================================
# ГЛАВНАЯ СТРАНИЦА
# =========================================

@app.route("/")
def home():
    leaderboard = []
    rating_error = None
    connection = None

    try:
        connection = get_db_connection()
        leaderboard = fetch_leaderboard(connection.cursor(), limit=10)
    except Exception as error:
        app.logger.exception("Ошибка загрузки рейтинга: %s", error)
        rating_error = "Рейтинг временно недоступен. Попробуй обновить страницу позже."
    finally:
        if connection:
            connection.close()

    return render_template(
        "index.html",
        leaderboard=leaderboard,
        rating_error=rating_error,
    )


# =========================================
# СТРАНИЦА ВЫБОРА ТЕСТОВ
# =========================================

@app.route("/tests")
def tests():
    return render_template("tests.html")


# =========================================
# СТРАНИЦА КАТЕГОРИИ
# =========================================

@app.route("/tests/<category>")
def category(category):
    category_settings = CATEGORY_SETTINGS.get(category)
    if category_settings is None:
        return "Категория не найдена", 404

    try:
        tests_list = get_tests_by_subject(category_settings["subject_id"])

        # Получаем список тестов, которые пользователь уже прошёл.
        completed_test_ids = set()

        if (
            session.get("user_id") is not None
            and session.get("role") != "admin"
        ):
            connection = get_db_connection()
            try:
                cursor = connection.cursor()
                execute_compat(cursor, """
                    SELECT TestID
                    FROM dbo.TestResults
                    WHERE UserID = ?
                """, (session["user_id"],))

                completed_test_ids = {
                    row[0] for row in cursor.fetchall()
                }
            finally:
                connection.close()

        category_info = {
            "title": category_settings["title"],
            "label": category_settings["label"],
            "description": category_settings["description"],
            "tests": tests_list,
        }

        return render_template(
            "category.html",
            category=category,
            category_info=category_info,
            completed_test_ids=completed_test_ids,
        )

    except Exception as error:
        app.logger.exception("Ошибка загрузки категории: %s", error)
        return (
            "Не удалось загрузить тесты. Проверь подключение к базе данных.",
            500,
        )


# =========================================
# СТРАНИЦА ПРОХОЖДЕНИЯ ТЕСТА
# =========================================
@app.route("/test/<int:test_id>")
def test(test_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        execute_compat(cursor, """
            SELECT TestID, TestName, SubjectID
            FROM dbo.Tests
            WHERE TestID = ?
        """, (test_id,))
        test_info = cursor.fetchone()

        if test_info is None:
            return "Тест не найден", 404

        # Гости могут открыть страницу теста, но не сами вопросы.
        if "user_id" not in session:
            return render_template(
                "test.html",
                test_id=test_id,
                test_info={"id": test_info[0], "title": test_info[1]},
                questions=[],
                requires_auth=True,
            )

        # Студент может пройти тест только один раз. Администратор — повторно.
        if session.get("role") != "admin":
            execute_compat(cursor, """
                SELECT TOP 1 ResultID
                FROM dbo.TestResults
                WHERE UserID = ? AND TestID = ?
            """, (session["user_id"], test_id))

            if cursor.fetchone() is not None:
                category_slug = next(
                    (
                        slug
                        for slug, settings in CATEGORY_SETTINGS.items()
                        if settings["subject_id"] == test_info[2]
                    ),
                    None,
                )
                if category_slug:
                    return redirect(url_for("category", category=category_slug))
                return redirect(url_for("tests"))
    finally:
        connection.close()

    try:
        questions = get_test_questions(test_id)
        if not questions:
            return "В этом тесте пока нет вопросов", 404

        return render_template(
            "test.html",
            test_id=test_id,
            test_info={"id": test_info[0], "title": test_info[1]},
            questions=questions,
            requires_auth=False,
        )
    except Exception as error:
        app.logger.exception("Ошибка загрузки теста: %s", error)
        return "Не удалось загрузить вопросы теста", 500


# =========================================
# ПРОВЕРКА ОТВЕТОВ И СОХРАНЕНИЕ РЕЗУЛЬТАТА
# =========================================

@app.route("/api/test/<int:test_id>/submit", methods=["POST"])
def submit_test(test_id):
    if "user_id" not in session:
        return json_error("Войди в аккаунт, чтобы проходить тесты.", 401)

    data = request.get_json(silent=True) or {}
    selected_answers = data.get("answers", {})

    if not isinstance(selected_answers, dict):
        return json_error("Некорректный формат ответов")

    connection = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor()

        # Студент может пройти каждый тест только один раз.
        # Администратор сохраняет возможность проверять тесты повторно.
        if session.get("role") != "admin":
            execute_compat(
                cursor,
                "SELECT pg_advisory_xact_lock(%s, %s)",
                (int(session["user_id"]), int(test_id)),
            )
            execute_compat(cursor, """
                SELECT TOP 1 ResultID
                FROM dbo.TestResults
                WHERE UserID = ? AND TestID = ?
            """, (session["user_id"], test_id))

            if cursor.fetchone() is not None:
                connection.rollback()
                return json_error(
                    "Вы уже прошли этот тест. Повторная попытка недоступна.",
                    409,
                )

        execute_compat(cursor, """
            SELECT
                q.QuestionID,
                q.QuestionText,
                a.AnswerID,
                a.AnswerText
            FROM dbo.TestQuestions AS tq
            INNER JOIN dbo.Questions AS q
                ON tq.QuestionID = q.QuestionID
            INNER JOIN dbo.Answers AS a
                ON a.QuestionID = q.QuestionID
                AND a.IsCorrect = 1
            WHERE tq.TestID = ?
            ORDER BY tq.TestQuestionID
        """, (test_id,))
        correct_rows = cursor.fetchall()

        if not correct_rows:
            return json_error("Тест не найден или в нём нет вопросов", 404)

        correct_by_question = {
            row[0]: {
                "correct_answer_id": row[2],
                "correct_answer_text": row[3],
            }
            for row in correct_rows
        }

        execute_compat(cursor, """
            SELECT q.QuestionID, q.QuestionText
            FROM dbo.TestQuestions AS tq
            INNER JOIN dbo.Questions AS q ON q.QuestionID = tq.QuestionID
            WHERE tq.TestID = ?
            ORDER BY tq.TestQuestionID
        """, (test_id,))
        question_rows = cursor.fetchall()

        if not question_rows:
            return json_error("В этом тесте пока нет вопросов", 404)

        details_to_save = []
        score = 0
        answered = 0

        for question_id, question_text in question_rows:
            correct = correct_by_question.get(question_id)
            if correct is None:
                raise ValueError(
                    f"Для вопроса {question_id} не найден правильный ответ"
                )

            raw_answer_id = selected_answers.get(str(question_id))
            selected_answer_id = None
            selected_answer_text = None
            is_correct = False

            if raw_answer_id is not None:
                try:
                    candidate_id = int(raw_answer_id)
                except (TypeError, ValueError):
                    candidate_id = None

                if candidate_id is not None:
                    execute_compat(cursor, """
                        SELECT AnswerText
                        FROM dbo.Answers
                        WHERE QuestionID = ? AND AnswerID = ?
                    """, (question_id, candidate_id))
                    selected_row = cursor.fetchone()

                    # Принимаем только вариант, относящийся к этому вопросу.
                    if selected_row is not None:
                        selected_answer_id = candidate_id
                        selected_answer_text = selected_row[0]
                        answered += 1
                        is_correct = (
                            candidate_id == correct["correct_answer_id"]
                        )

            if is_correct:
                score += 1

            details_to_save.append((
                question_id,
                question_text,
                selected_answer_id,
                selected_answer_text,
                correct["correct_answer_id"],
                correct["correct_answer_text"],
                is_correct,
            ))

        total = len(question_rows)
        percentage = round(score / total * 100)

        cursor.execute(
            '''
            INSERT INTO public."TestResults"
                ("UserID", "TestID", "Score", "CompletedAt")
            VALUES (%s, %s, %s, CURRENT_TIMESTAMP)
            RETURNING "ResultID"
            ''',
            (session["user_id"], test_id, score),
        )
        result_id = cursor.fetchone()[0]

        for detail in details_to_save:
            cursor.execute(
                '''
                INSERT INTO public."TestResultAnswers" (
                    "ResultID",
                    "QuestionID",
                    "QuestionText",
                    "SelectedAnswerID",
                    "SelectedAnswerText",
                    "CorrectAnswerID",
                    "CorrectAnswerText",
                    "IsCorrect"
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ''',
                (result_id, *detail),
            )

        connection.commit()
        return jsonify({
            "result_id": result_id,
            "score": score,
            "total": total,
            "answered": answered,
            "percentage": percentage,
            "details": [
                {
                    "question": detail[1],
                    "selected_answer": detail[3],
                    "correct_answer": detail[5],
                    "is_correct": detail[6],
                }
                for detail in details_to_save
            ],
        })

    except Exception as error:
        if connection:
            connection.rollback()
        app.logger.exception("Ошибка проверки ответов: %s", error)
        return json_error("Не удалось проверить ответы", 500)
    finally:
        if connection:
            connection.close()


# =========================================
# РЕГИСТРАЦИЯ
# =========================================

@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "GET":
        return redirect(url_for("profile"))
    full_name = request.form.get("full_name", "").strip()
    login_value = request.form.get("login", "").strip()
    password = request.form.get("password", "")

    if not full_name or not login_value or not password:
        return redirect(url_for("profile", error="Заполни все поля для регистрации"))

    if len(full_name) > 100 or len(login_value) > 50:
        return redirect(url_for(
            "profile",
            error="Имя должно быть не длиннее 100, логин — не длиннее 50 символов",
        ))

    if len(password) < 8:
        return redirect(url_for(
            "profile", error="Пароль должен содержать минимум 8 символов"
        ))

    connection = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor()
        execute_compat(
            cursor,
            "SELECT UserID FROM dbo.Users WHERE Login = ?",
            (login_value,),
        )
        if cursor.fetchone() is not None:
            return redirect(url_for(
                "profile", error="Пользователь с таким логином уже существует"
            ))

        password_hash = generate_password_hash(password)
        execute_compat(cursor, """
            INSERT INTO dbo.Users (FullName, Login, PasswordHash, Role)
            VALUES (?, ?, ?, ?)
        """, (full_name, login_value, password_hash, "student"))
        connection.commit()

        execute_compat(cursor, """
            SELECT UserID, FullName, Login, Role
            FROM dbo.Users
            WHERE Login = ?
        """, (login_value,))
        user = cursor.fetchone()

        if user is None:
            return redirect(url_for(
                "profile", error="Не удалось создать аккаунт"
            ))

        session.clear()
        session["user_id"] = user[0]
        session["full_name"] = user[1]
        session["login"] = user[2]
        session["role"] = user[3]
        return redirect(url_for("profile"))

    except Exception as error:
        if connection:
            connection.rollback()
        app.logger.exception("Ошибка регистрации: %s", error)
        return redirect(url_for(
            "profile",
            error="Не удалось зарегистрироваться. Попробуй ещё раз.",
        ))
    finally:
        if connection:
            connection.close()


# =========================================
# ВХОД В АККАУНТ
# =========================================

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        return redirect(url_for("profile"))
    login_value = request.form.get("login", "").strip()
    password = request.form.get("password", "")

    if not login_value or not password:
        return redirect(url_for("profile", error="Введи логин и пароль"))

    connection = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor()
        execute_compat(cursor, """
            SELECT UserID, FullName, Login, PasswordHash, Role
            FROM dbo.Users
            WHERE Login = ?
        """, (login_value,))
        user = cursor.fetchone()

        if user is None or not check_password_hash(user[3], password):
            return redirect(url_for(
                "profile", error="Неверный логин или пароль"
            ))

        session.clear()
        session["user_id"] = user[0]
        session["full_name"] = user[1]
        session["login"] = user[2]
        session["role"] = user[4]
        return redirect(url_for("profile"))

    except Exception as error:
        app.logger.exception("Ошибка входа: %s", error)
        return redirect(url_for(
            "profile", error="Не удалось выполнить вход"
        ))
    finally:
        if connection:
            connection.close()


# =========================================
# ВЫХОД ИЗ АККАУНТА
# =========================================

@app.route("/logout", methods=["GET", "POST"])
def logout():
    session.clear()
    return redirect(url_for("profile"))


# =========================================
# ЛИЧНЫЙ КАБИНЕТ
# =========================================

@app.route("/profile")
def profile():
    profile_data = {
        "logged_in": "user_id" in session,
        "username": session.get("full_name"),
        "nickname": "@" + session.get("login", ""),
        "role": session.get("role"),
        "error": request.args.get("error"),
        "admin_data": None,
        "history": [],
        "leaderboard": [],
        "current_student": None,
    }

    if "user_id" in session:
        connection = None
        try:
            connection = get_db_connection()
            cursor = connection.cursor()

            if session.get("role") == "admin":
                profile_data["admin_data"] = get_admin_overview()
            else:
                execute_compat(cursor, """
                    SELECT
                        tr.ResultID,
                        t.TestName,
                        tr.Score,
                        tr.CompletedAt,
                        (SELECT COUNT(*)
                         FROM dbo.TestQuestions tq
                         WHERE tq.TestID = tr.TestID) AS TotalQuestions
                    FROM dbo.TestResults tr
                    INNER JOIN dbo.Tests t ON t.TestID = tr.TestID
                    WHERE tr.UserID = ?
                    ORDER BY tr.CompletedAt DESC, tr.ResultID DESC
                """, (session["user_id"],))
                profile_data["history"] = [
                    {
                        "id": row[0],
                        "test_name": row[1],
                        "score": row[2],
                        "completed_at": row[3],
                        "total": row[4],
                        "details": [],
                    }
                    for row in cursor.fetchall()
                ]

                # Подробности привязаны к результатам только текущего пользователя.
                for history_item in profile_data["history"]:
                    cursor.execute(
                        """
                        SELECT
                            "QuestionText",
                            "SelectedAnswerText",
                            "CorrectAnswerText",
                            "IsCorrect"
                        FROM public."TestResultAnswers"
                        WHERE "ResultID" = %s
                        ORDER BY "DetailID"
                        """,
                        (history_item["id"],),
                    )
                    history_item["details"] = [
                        {
                            "question_text": row[0],
                            "selected_answer_text": row[1],
                            "correct_answer_text": row[2],
                            "is_correct": row[3],
                        }
                        for row in cursor.fetchall()
                    ]

                full_leaderboard = fetch_leaderboard(cursor)
                profile_data["leaderboard"] = full_leaderboard[:10]
                profile_data["current_student"] = next(
                    (
                        student
                        for student in full_leaderboard
                        if student["user_id"] == session["user_id"]
                    ),
                    None,
                )
        except Exception as error:
            app.logger.exception("Ошибка загрузки профиля: %s", error)
            profile_data["profile_error"] = (
                "Не удалось загрузить данные профиля."
            )
        finally:
            if connection:
                connection.close()

    return render_template("profile.html", **profile_data)


# =========================================
# АДМИНИСТРАТИВНЫЙ API: СПРАВОЧНЫЕ ДАННЫЕ
# =========================================

@app.route("/admin/data", methods=["GET"])
@admin_required
def admin_data():
    try:
        return jsonify(get_admin_overview())
    except Exception as error:
        app.logger.exception("Ошибка получения административных данных: %s", error)
        return json_error("Не удалось загрузить данные", 500)


@app.route("/admin/subjects", methods=["GET"])
@admin_required
def admin_subjects():
    connection = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor()
        execute_compat(cursor, """
            SELECT SubjectID, SubjectName
            FROM dbo.Subjects
            ORDER BY SubjectID
        """)
        return jsonify([
            {"id": row[0], "name": row[1]}
            for row in cursor.fetchall()
        ])
    except Exception as error:
        app.logger.exception("Ошибка получения категорий: %s", error)
        return json_error("Не удалось загрузить категории", 500)
    finally:
        if connection:
            connection.close()


# =========================================
# АДМИНИСТРИРОВАНИЕ ТЕСТОВ
# =========================================

@app.route("/admin/tests", methods=["GET"])
@admin_required
def admin_tests():
    connection = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor()
        execute_compat(cursor, """
            SELECT
                t.TestID,
                t.TestName,
                t.SubjectID,
                s.SubjectName,
                COUNT(tq.QuestionID) AS QuestionCount
            FROM dbo.Tests t
            INNER JOIN dbo.Subjects s ON s.SubjectID = t.SubjectID
            LEFT JOIN dbo.TestQuestions tq ON tq.TestID = t.TestID
            GROUP BY t.TestID, t.TestName, t.SubjectID, s.SubjectName
            ORDER BY t.TestID
        """)
        return jsonify([
            {
                "id": row[0],
                "name": row[1],
                "subject_id": row[2],
                "subject_name": row[3],
                "question_count": row[4],
            }
            for row in cursor.fetchall()
        ])
    except Exception as error:
        app.logger.exception("Ошибка получения тестов: %s", error)
        return json_error("Не удалось загрузить тесты", 500)
    finally:
        if connection:
            connection.close()


@app.route("/admin/tests", methods=["POST"])
@admin_required
def create_test():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    subject_id = data.get("subject_id")

    if not name:
        return json_error("Укажи название теста")
    try:
        subject_id = int(subject_id)
    except (TypeError, ValueError):
        return json_error("Выбрана некорректная категория")

    connection = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor()
        execute_compat(
            cursor,
            "SELECT SubjectID FROM dbo.Subjects WHERE SubjectID = ?",
            (subject_id,),
        )
        execute_compat(
            cursor,
            "SELECT SubjectID FROM dbo.Subjects WHERE SubjectID = ?",
            (subject_id,),
        )
        if cursor.fetchone() is None:
            return json_error("Категория не найдена", 404)

        execute_compat(cursor, """
            INSERT INTO dbo.Tests (SubjectID, TestName, CreatedAt)
            VALUES (?, ?, SYSDATETIME())
        """, (subject_id, name))

        connection.commit()
        return jsonify({"message": "Тест создан"}), 201
    except Exception as error:
        if connection:
            connection.rollback()
        app.logger.exception("Ошибка создания теста: %s", error)
        return json_error("Не удалось создать тест", 500)
    finally:
        if connection:
            connection.close()


@app.route("/admin/tests/<int:test_id>", methods=["PUT"])
@admin_required
def update_test(test_id):
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    subject_id = data.get("subject_id")

    if not name:
        return json_error("Укажи название теста")
    try:
        subject_id = int(subject_id)
    except (TypeError, ValueError):
        return json_error("Выбрана некорректная категория")

    connection = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor()
        execute_compat(
            cursor,
            "SELECT SubjectID FROM dbo.Subjects WHERE SubjectID = ?",
            (subject_id,),
        )
        if cursor.fetchone() is None:
            return json_error("Категория не найдена", 404)

        execute_compat(cursor, """
            UPDATE dbo.Tests
            SET TestName = ?, SubjectID = ?
            WHERE TestID = ?
        """, (name, subject_id, test_id))
        if cursor.rowcount == 0:
            return json_error("Тест не найден", 404)
        connection.commit()
        return jsonify({"message": "Тест обновлён"})
    except Exception as error:
        if connection:
            connection.rollback()
        app.logger.exception("Ошибка изменения теста: %s", error)
        return json_error("Не удалось изменить тест", 500)
    finally:
        if connection:
            connection.close()


@app.route("/admin/tests/<int:test_id>", methods=["DELETE"])
@admin_required
def delete_test(test_id):
    connection = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor()

        execute_compat(
            cursor,
            "SELECT TestID FROM dbo.Tests WHERE TestID = ?",
            (test_id,),
        )
        if cursor.fetchone() is None:
            return json_error("Тест не найден", 404)

        # Удаляем зависимые результаты и связи. Вопросы банка остаются.
        execute_compat(
            cursor,
            "DELETE FROM dbo.TestResults WHERE TestID = ?", (test_id,)
        )
        execute_compat(
            cursor,
            "DELETE FROM dbo.TestQuestions WHERE TestID = ?", (test_id,)
        )
        execute_compat(
            cursor,
            "DELETE FROM dbo.Tests WHERE TestID = ?", (test_id,)
        )
        connection.commit()
        return jsonify({"message": "Тест и связанные с ним результаты удалены"})
    except Exception as error:
        if connection:
            connection.rollback()
        app.logger.exception("Ошибка удаления теста: %s", error)
        return json_error("Не удалось удалить тест", 500)
    finally:
        if connection:
            connection.close()


# =========================================
# АДМИНИСТРИРОВАНИЕ БАНКА ВОПРОСОВ
# =========================================

@app.route("/admin/questions", methods=["GET"])
@admin_required
def admin_questions():
    connection = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor()
        execute_compat(cursor, """
            SELECT
                q.QuestionID,
                q.QuestionText,
                q.SubjectID,
                s.SubjectName,
                COUNT(DISTINCT a.AnswerID) AS AnswerCount,
                COUNT(DISTINCT tq.TestID) AS TestCount
            FROM dbo.Questions q
            INNER JOIN dbo.Subjects s ON s.SubjectID = q.SubjectID
            LEFT JOIN dbo.Answers a ON a.QuestionID = q.QuestionID
            LEFT JOIN dbo.TestQuestions tq ON tq.QuestionID = q.QuestionID
            GROUP BY q.QuestionID, q.QuestionText, q.SubjectID, s.SubjectName
            ORDER BY q.QuestionID DESC
        """)
        questions = [
            {
                "id": row[0],
                "text": row[1],
                "subject_id": row[2],
                "subject_name": row[3],
                "answer_count": row[4],
                "test_count": row[5],
            }
            for row in cursor.fetchall()
        ]
        return jsonify(questions)
    except Exception as error:
        app.logger.exception("Ошибка получения банка вопросов: %s", error)
        return json_error("Не удалось загрузить банк вопросов", 500)
    finally:
        if connection:
            connection.close()


def validate_question_payload(data):
    text = str(data.get("question_text", "")).strip()
    answers = data.get("answers")
    subject_id = data.get("subject_id")
    test_id = data.get("test_id")

    if not text:
        return None, "Текст вопроса не может быть пустым"
    if not isinstance(answers, list) or len(answers) < 2:
        return None, "Добавь минимум два варианта ответа"

    cleaned_answers = []
    correct_count = 0
    for answer in answers:
        if not isinstance(answer, dict):
            return None, "Некорректный вариант ответа"
        answer_text = str(answer.get("text", "")).strip()
        is_correct = answer.get("is_correct") is True
        if not answer_text:
            return None, "Текст варианта ответа не может быть пустым"
        cleaned_answers.append((answer_text, is_correct))
        if is_correct:
            correct_count += 1

    if correct_count != 1:
        return None, "Отметь ровно один правильный ответ"

    try:
        subject_id = int(subject_id)
        test_id = int(test_id)
    except (TypeError, ValueError):
        return None, "Выбери категорию и тест"

    return {
        "question_text": text,
        "answers": cleaned_answers,
        "subject_id": subject_id,
        "test_id": test_id,
    }, None


@app.route("/admin/questions", methods=["POST"])
@admin_required
def create_question():
    data = request.get_json(silent=True) or {}
    payload, error_message = validate_question_payload(data)
    if error_message:
        return json_error(error_message)

    connection = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor()

        execute_compat(
            cursor,
            "SELECT SubjectID FROM dbo.Subjects WHERE SubjectID = ?",
            (payload["subject_id"],),
        )
        if cursor.fetchone() is None:
            return json_error("Категория не найдена", 404)

        execute_compat(
            cursor,
            "SELECT TestID, SubjectID FROM dbo.Tests WHERE TestID = ?",
            (payload["test_id"],),
        )
        test_row = cursor.fetchone()
        if test_row is None:
            return json_error("Тест не найден", 404)
        if test_row[1] != payload["subject_id"]:
            return json_error("Категория вопроса должна совпадать с категорией теста")

        execute_compat(cursor, """
            INSERT INTO dbo.Questions (SubjectID, QuestionText)
            VALUES (?, ?)
            RETURNING QuestionID
        """, (payload["subject_id"], payload["question_text"]))
        question_id = cursor.fetchone()[0]

        for answer_text, is_correct in payload["answers"]:
            execute_compat(cursor, """
                INSERT INTO dbo.Answers (QuestionID, AnswerText, IsCorrect)
                VALUES (?, ?, ?)
            """, (question_id, answer_text, is_correct))

        execute_compat(cursor, """
            INSERT INTO dbo.TestQuestions (TestID, QuestionID)
            VALUES (?, ?)
        """, (payload["test_id"], question_id))

        connection.commit()
        return jsonify({
            "message": "Вопрос добавлен в банк и включён в тест",
            "question_id": question_id,
        }), 201
    except Exception as error:
        if connection:
            connection.rollback()
        app.logger.exception("Ошибка добавления вопроса: %s", error)
        return json_error("Не удалось добавить вопрос", 500)
    finally:
        if connection:
            connection.close()


@app.route("/admin/questions/<int:question_id>", methods=["GET"])
@admin_required
def get_admin_question(question_id):
    connection = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor()
        execute_compat(cursor, """
            SELECT QuestionID, SubjectID, QuestionText
            FROM dbo.Questions
            WHERE QuestionID = ?
        """, (question_id,))
        question = cursor.fetchone()
        if question is None:
            return json_error("Вопрос не найден", 404)

        execute_compat(cursor, """
            SELECT AnswerID, AnswerText, IsCorrect
            FROM dbo.Answers
            WHERE QuestionID = ?
            ORDER BY AnswerID
        """, (question_id,))
        answers = [
            {"id": row[0], "text": row[1], "is_correct": bool(row[2])}
            for row in cursor.fetchall()
        ]

        execute_compat(cursor, """
            SELECT TestID
            FROM dbo.TestQuestions
            WHERE QuestionID = ?
        """, (question_id,))
        test_ids = [row[0] for row in cursor.fetchall()]

        return jsonify({
            "id": question[0],
            "subject_id": question[1],
            "question_text": question[2],
            "answers": answers,
            "test_ids": test_ids,
        })
    except Exception as error:
        app.logger.exception("Ошибка получения вопроса: %s", error)
        return json_error("Не удалось загрузить вопрос", 500)
    finally:
        if connection:
            connection.close()


@app.route("/admin/questions/<int:question_id>", methods=["PUT"])
@admin_required
def update_question(question_id):
    data = request.get_json(silent=True) or {}
    payload, error_message = validate_question_payload(data)
    if error_message:
        return json_error(error_message)

    connection = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor()

        execute_compat(
            cursor,
            "SELECT QuestionID FROM dbo.Questions WHERE QuestionID = ?",
            (question_id,),
        )
        if cursor.fetchone() is None:
            return json_error("Вопрос не найден", 404)

        execute_compat(
            cursor,
            "SELECT SubjectID FROM dbo.Subjects WHERE SubjectID = ?",
            (payload["subject_id"],),
        )
        if cursor.fetchone() is None:
            return json_error("Категория не найдена", 404)

        execute_compat(
            cursor,
            "SELECT SubjectID FROM dbo.Tests WHERE TestID = ?",
            (payload["test_id"],),
        )
        test_row = cursor.fetchone()
        if test_row is None:
            return json_error("Тест не найден", 404)
        if test_row[0] != payload["subject_id"]:
            return json_error("Категория вопроса должна совпадать с категорией теста")

        execute_compat(cursor, """
            UPDATE dbo.Questions
            SET SubjectID = ?, QuestionText = ?
            WHERE QuestionID = ?
        """, (payload["subject_id"], payload["question_text"], question_id))

        execute_compat(
            cursor,
            "DELETE FROM dbo.Answers WHERE QuestionID = ?", (question_id,)
        )
        for answer_text, is_correct in payload["answers"]:
            execute_compat(cursor, """
                INSERT INTO dbo.Answers (QuestionID, AnswerText, IsCorrect)
                VALUES (?, ?, ?)
            """, (question_id, answer_text, is_correct))

        execute_compat(
            cursor,
            "DELETE FROM dbo.TestQuestions WHERE QuestionID = ?", (question_id,)
        )
        execute_compat(cursor, """
            INSERT INTO dbo.TestQuestions (TestID, QuestionID)
            VALUES (?, ?)
        """, (payload["test_id"], question_id))

        connection.commit()
        return jsonify({"message": "Вопрос обновлён"})
    except Exception as error:
        if connection:
            connection.rollback()
        app.logger.exception("Ошибка изменения вопроса: %s", error)
        return json_error("Не удалось изменить вопрос", 500)
    finally:
        if connection:
            connection.close()


@app.route("/admin/questions/<int:question_id>", methods=["DELETE"])
@admin_required
def delete_question(question_id):
    connection = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor()
        execute_compat(
            cursor,
            "SELECT QuestionID FROM dbo.Questions WHERE QuestionID = ?",
            (question_id,),
        )
        if cursor.fetchone() is None:
            return json_error("Вопрос не найден", 404)

        execute_compat(
            cursor,
            "DELETE FROM dbo.TestQuestions WHERE QuestionID = ?", (question_id,)
        )
        execute_compat(
            cursor,
            "DELETE FROM dbo.Answers WHERE QuestionID = ?", (question_id,)
        )
        execute_compat(
            cursor,
            "DELETE FROM dbo.Questions WHERE QuestionID = ?", (question_id,)
        )
        connection.commit()
        return jsonify({"message": "Вопрос удалён из банка"})
    except Exception as error:
        if connection:
            connection.rollback()
        app.logger.exception("Ошибка удаления вопроса: %s", error)
        return json_error("Не удалось удалить вопрос", 500)
    finally:
        if connection:
            connection.close()


# =========================================
# РЕЗУЛЬТАТЫ И СТАТИСТИКА ДЛЯ АДМИНИСТРАТОРА
# =========================================

@app.route("/admin/results", methods=["GET"])
@admin_required
def admin_results():
    connection = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor()
        execute_compat(cursor, """
            SELECT
                tr.ResultID,
                u.FullName,
                u.Login,
                t.TestName,
                s.SubjectName,
                tr.Score,
                (SELECT COUNT(*)
                 FROM dbo.TestQuestions tq
                 WHERE tq.TestID = tr.TestID) AS TotalQuestions,
                tr.CompletedAt
            FROM dbo.TestResults tr
            INNER JOIN dbo.Users u ON u.UserID = tr.UserID
            INNER JOIN dbo.Tests t ON t.TestID = tr.TestID
            INNER JOIN dbo.Subjects s ON s.SubjectID = t.SubjectID
            ORDER BY tr.CompletedAt DESC, tr.ResultID DESC
        """)
        results = [
            {
                "id": row[0],
                "full_name": row[1],
                "login": row[2],
                "test_name": row[3],
                "subject_name": row[4],
                "score": row[5],
                "total": row[6],
                "completed_at": row[7],
            }
            for row in cursor.fetchall()
        ]
        return jsonify(results)
    except Exception as error:
        app.logger.exception("Ошибка получения результатов: %s", error)
        return json_error("Не удалось загрузить результаты", 500)
    finally:
        if connection:
            connection.close()


@app.route("/admin/statistics", methods=["GET"])
@admin_required
def admin_statistics():
    connection = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor()

        execute_compat(cursor, """
            SELECT
                s.SubjectName,
                COUNT(tr.ResultID) AS Attempts,
                AVG(CAST(
                    CASE WHEN totals.TotalQuestions > 0
                    THEN tr.Score * 100.0 / totals.TotalQuestions
                    ELSE 0 END AS float
                )) AS AveragePercent
            FROM dbo.Subjects s
            LEFT JOIN dbo.Tests t ON t.SubjectID = s.SubjectID
            LEFT JOIN dbo.TestResults tr ON tr.TestID = t.TestID
            LEFT JOIN LATERAL (
                SELECT COUNT(*) AS TotalQuestions
                FROM dbo.TestQuestions tq
                WHERE tq.TestID = t.TestID
            ) totals ON TRUE
            GROUP BY s.SubjectID, s.SubjectName
            ORDER BY s.SubjectID
        """)
        by_subject = [
            {
                "subject": row[0],
                "attempts": row[1],
                "average_percent": (
                    round(float(row[2]), 1) if row[2] is not None else 0
                ),
            }
            for row in cursor.fetchall()
        ]

        execute_compat(cursor, """
            SELECT
                t.TestID,
                t.TestName,
                COUNT(tr.ResultID) AS Attempts,
                AVG(CAST(
                    CASE WHEN totals.TotalQuestions > 0
                    THEN tr.Score * 100.0 / totals.TotalQuestions
                    ELSE 0 END AS float
                )) AS AveragePercent
            FROM dbo.Tests t
            LEFT JOIN dbo.TestResults tr ON tr.TestID = t.TestID
            LEFT JOIN LATERAL (
                SELECT COUNT(*) AS TotalQuestions
                FROM dbo.TestQuestions tq
                WHERE tq.TestID = t.TestID
            ) totals ON TRUE
            GROUP BY t.TestID, t.TestName
            ORDER BY t.TestID
        """)
        by_test = [
            {
                "test_id": row[0],
                "test_name": row[1],
                "attempts": row[2],
                "average_percent": (
                    round(float(row[3]), 1) if row[3] is not None else 0
                ),
            }
            for row in cursor.fetchall()
        ]

        return jsonify({
            "by_subject": by_subject,
            "by_test": by_test,
        })
    except Exception as error:
        app.logger.exception("Ошибка расчёта статистики: %s", error)
        return json_error("Не удалось рассчитать статистику", 500)
    finally:
        if connection:
            connection.close()


# =========================================
# ЗАПУСК ПРИЛОЖЕНИЯ
# =========================================

if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 5000)),
        debug=False,
    )