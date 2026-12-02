
import mssql_python

CONNECTION_STRING = (
    r"Server=.\SQLEXPRESS;"
    "Database=StudyTest;"
    "Trusted_Connection=yes;"
    "Encrypt=yes;"
    "TrustServerCertificate=yes;"
)

connection = None

try:
    connection = mssql_python.connect(
        CONNECTION_STRING,
        timeout=15
    )

    cursor = connection.cursor()

    cursor.execute("""
        SELECT
            DB_NAME() AS DatabaseName,
            (SELECT COUNT(*) FROM dbo.Tests) AS TestsCount,
            (SELECT COUNT(*) FROM dbo.Questions) AS QuestionsCount
    """)

    result = cursor.fetchone()

    print("Подключение успешно!")
    print("База данных:", result[0])
    print("Количество тестов:", result[1])
    print("Количество вопросов:", result[2])

except Exception as error:
    print("Ошибка подключения:")
    print(error)

finally:
    if connection is not None:
        connection.close()
