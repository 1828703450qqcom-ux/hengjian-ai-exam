import unittest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.deps import create_token
from app.models import AuditLog, Course, Exam, Paper, PaperQuestion, Question, User
from app.routers import system


class SystemSecurityTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(engine)
        self.SessionLocal = sessionmaker(bind=engine)

        app = FastAPI()
        app.include_router(system.router)

        def override_get_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(app)

        with self.SessionLocal() as db:
            teacher = User(username="t1", name="张老师", role="teacher", status="active")
            teacher.set_password("pass123")
            student = User(
                username="s1",
                name="李同学",
                role="student",
                student_no="20260001",
                status="active",
            )
            student.set_password("pass123")
            disabled = User(username="ban1", name="禁用用户", role="teacher", status="disabled")
            disabled.set_password("pass123")
            db.add_all([teacher, student, disabled])
            db.flush()

            course = Course(code="CS101", name="算法导论", teacher_id=teacher.id)
            db.add(course)
            db.flush()

            question = Question(
                course_id=course.id,
                type="single_choice",
                subject="算法",
                stem="动态规划的最优子结构性质是什么？",
                answer="A",
            )
            paper = Paper(course_id=course.id, title="算法期中试卷", total_score=100.0)
            db.add_all([question, paper])
            db.flush()

            db.add(PaperQuestion(paper_id=paper.id, question_id=question.id, score=10.0))
            db.add(Exam(course_id=course.id, paper_id=paper.id, title="算法期中考试", status="published"))
            db.add(AuditLog(action="create_exam", target="exam:1", detail={"ok": True}))
            db.commit()

            self.teacher_token = create_token(teacher)
            self.student_token = create_token(student)
            self.disabled_token = create_token(disabled)
            self.teacher_id = teacher.id
            self.student_id = student.id
            self.course_id = course.id

    def _auth(self, token: str) -> dict:
        return {"Authorization": f"Bearer {token}"}

    def test_disabled_user_token_rejected(self):
        resp = self.client.get("/api/system/todos", headers=self._auth(self.disabled_token))
        self.assertEqual(resp.status_code, 403)

    def test_student_blocked_from_admin_teacher_system_endpoints(self):
        headers = self._auth(self.student_token)
        self.assertEqual(self.client.get("/api/system/users", headers=headers).status_code, 403)
        self.assertEqual(self.client.get("/api/system/audit", headers=headers).status_code, 403)
        self.assertEqual(
            self.client.post(
                f"/api/system/courses/{self.course_id}/teachers",
                json={"teacher_id": self.student_id},
                headers=headers,
            ).status_code,
            403,
        )

    def test_course_teacher_management_returns_proper_http_status_codes(self):
        headers = self._auth(self.teacher_token)
        missing = self.client.post(
            f"/api/system/courses/{self.course_id}/teachers",
            json={},
            headers=headers,
        )
        self.assertEqual(missing.status_code, 400)

        student_as_teacher = self.client.post(
            f"/api/system/courses/{self.course_id}/teachers",
            json={"teacher_id": self.student_id},
            headers=headers,
        )
        self.assertEqual(student_as_teacher.status_code, 400)

        added = self.client.post(
            f"/api/system/courses/{self.course_id}/teachers",
            json={"teacher_id": self.teacher_id, "can_grade": True},
            headers=headers,
        )
        self.assertEqual(added.status_code, 200)

        duplicate = self.client.post(
            f"/api/system/courses/{self.course_id}/teachers",
            json={"teacher_id": self.teacher_id},
            headers=headers,
        )
        self.assertEqual(duplicate.status_code, 400)

        not_found = self.client.delete(
            f"/api/system/courses/{self.course_id}/teachers/9999",
            headers=headers,
        )
        self.assertEqual(not_found.status_code, 404)

    def test_global_search_uses_valid_columns_and_redacts_for_students(self):
        staff_resp = self.client.get(
            "/api/system/search",
            params={"q": "算法", "type": "all"},
            headers=self._auth(self.teacher_token),
        )
        self.assertEqual(staff_resp.status_code, 200)
        staff_results = staff_resp.json()["results"]
        self.assertEqual(len(staff_results["exams"]), 1)
        self.assertEqual(len(staff_results["questions"]), 1)
        self.assertEqual(staff_results["papers"][0]["question_count"], 1)

        user_search = self.client.get(
            "/api/system/search",
            params={"q": "20260001", "type": "user"},
            headers=self._auth(self.teacher_token),
        )
        self.assertEqual(user_search.status_code, 200)
        self.assertEqual(len(user_search.json()["results"]["users"]), 1)

        student_resp = self.client.get(
            "/api/system/search",
            params={"q": "算法", "type": "all"},
            headers=self._auth(self.student_token),
        )
        self.assertEqual(student_resp.status_code, 200)
        student_results = student_resp.json()["results"]
        self.assertEqual(len(student_results["exams"]), 1)
        self.assertEqual(student_results["questions"], [])
        self.assertEqual(student_results["papers"], [])
        self.assertEqual(student_results["users"], [])


if __name__ == "__main__":
    unittest.main()
