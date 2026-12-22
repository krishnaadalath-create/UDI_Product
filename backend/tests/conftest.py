"""Suite-wide test setup."""
import pytest

from udi.connectors.database import spec as dbspec


@pytest.fixture(autouse=True, scope="session")
def _database_files_allowed_under_pytest_tmp(tmp_path_factory):
    """File-based databases (SQLite, Access) are refused unless their directory is allowlisted (UDI_DATABASE_FILE_DIRS). Tests create them under pytest's
    temporary directory, so exactly that directory is allowed for the test session."""
    dbspec.set_file_dirs_for_tests(str(tmp_path_factory.getbasetemp()))
    yield
    dbspec.set_file_dirs_for_tests(None)
