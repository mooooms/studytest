USE StudyTest;
GO

SELECT
    OBJECT_NAME(fk.parent_object_id) AS TableName,
    OBJECT_NAME(fk.referenced_object_id) AS RelatedTable
FROM sys.foreign_keys fk
ORDER BY TableName;
GO