import unittest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.deps import create_token
from app.models import (
    Course,
    Exam,
    ExamSession,
    GradingRecord,
    Paper,
    ProctorEvent,
    Question,
    StudentAnswer,
    User,
)
from app.routers import exam_enhanced, proctor


class ProctorAndEnhancedSecurityTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(engine)
        self.SessionLocal = sessionmaker(bind=engine)

        app = FastAPI()
        app.include_router(proctor.router)
        app.include_router(exam_enhanced.router)

        def override_get_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(app)

        with self.SessionLocal() as db:
            teacher = User(username="t1", name="赵老师", role="teacher", status="active")
            teacher.set_password("pass123")
            s1 = User(username="s1", name="考生一", role="student", student_no="20261001", status="active")
            s1.set_password("pass123")
            s2 = User(username="s2", name="考生二", role="student", student_no="20261002", status="active")
            s2.set_password("pass123")
            db.add_all([teacher, s1, s2])
            db.flush()

            course = Course(code="CS401", name="计算机网络", teacher_id=teacher.id)
            db.add(course)
            db.flush()

            q = Question(course_id=course.id, type="subjective", subject="TCP", stem="简述三次握手")
            paper = Paper(course_id=course.id, title="网络期末卷", total_score=100.0)
            db.add_all([q, paper])
            db.flush()

            exam = Exam(course_id=course.id, paper_id=paper.id, title="网络期末", status="finished")
            db.add(exam)
            db.flush()

            sess_active = ExamSession(exam_id=exam.id, user_id=s1.id, status="in_progress")
            sess_submitted = ExamSession(exam_id=exam.id, user_id=s2.id, status="submitted")
            db.add_all([sess_active, sess_submitted])
            db.flush()

            sa = StudentAnswer(
                session_id=sess_submitted.id,
                question_id=q.id,
                answer="SYN SYN-ACK ACK",
                teacher_score=8.0,
                final_score=8.0,
                grading_status="teacher_graded",
            )
            db.add(sa)
            db.flush()
            db.add(
                GradingRecord(
                    session_id=sess_submitted.id,
                    question_id=q.id,
                    answer_id=sa.id,
                    grader_id=teacher.id,
                    score=8.0,
                    grading_round=1,
                    is_ai=False,
                )
            )
            db.add(ProctorEvent(session_id=sess_active.id, event_type="look_away", severity="low"))
            db.commit()

            self.teacher_token = create_token(teacher)
            self.s1_token = create_token(s1)
            self.s2_token = create_token(s2)
            self.active_sid = sess_active.id
            self.submitted_sid = sess_submitted.id
            self.answer_id = sa.id
            self.exam_id = exam.id

    def _auth(self, token: str) -> dict:
        return {"Authorization": f"Bearer {token}"}

    def test_proctor_report_evidence_idor_and_verify_auth(self):
        self.assertEqual(self.client.post("/api/proctor/verify", json={"chain": []}).status_code, 401)
        self.assertEqual(
            self.client.get(
                f"/api/proctor/session/{self.active_sid}/report",
                headers=self._auth(self.s2_token),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(
                f"/api/proctor/session/{self.active_sid}/evidence",
                headers=self._auth(self.s2_token),
            ).status_code,
            403,
        )

        owner_report = self.client.get(
            f"/api/proctor/session/{self.active_sid}/report",
            headers=self._auth(self.s1_token),
        )
        self.assertEqual(owner_report.status_code, 200)

        admin_detail = self.client.get(
            f"/api/proctor/admin/session/{self.active_sid}/detail",
            headers=self._auth(self.teacher_token),
        )
        self.assertEqual(admin_detail.status_code, 200)
        self.assertIsNone(admin_detail.json()["session"]["end_time"])

    def test_enhanced_controls_block_students_and_fix_orm_queries(self):
        s_headers = self._auth(self.s1_token)
        self.assertEqual(
            self.client.post(
                "/api/exams-enhanced/extend-time",
                json={"session_id": self.active_sid, "extra_minutes": 30},
                headers=s_headers,
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/exams-enhanced/restore-exam",
                json={"session_id": self.submitted_sid},
                headers=s_headers,
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/exams-enhanced/grading-quality/check",
                json={"answer_id": self.answer_id, "action": "reject"},
                headers=s_headers,
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.get("/api/exams-enhanced/archive/list", headers=s_headers).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(
                "/api/exams-enhanced/archive/student-search",
                params={"student_no": "20261001"},
                headers=s_headers,
            ).status_code,
            403,
        )

        t_headers = self._auth(self.teacher_token)
        bad_extend = self.client.post(
            "/api/exams-enhanced/extend-time",
            json={"session_id": self.active_sid, "extra_minutes": -10},
            headers=t_headers,
        )
        self.assertEqual(bad_extend.status_code, 400)

        check_ok = self.client.post(
            "/api/exams-enhanced/grading-quality/check",
            json={"answer_id": self.answer_id, "action": "sample"},
            headers=t_headers,
        )
        self.assertEqual(check_ok.status_code, 200)

        arch_list = self.client.get("/api/exams-enhanced/archive/list", headers=t_headers)
        self.assertEqual(arch_list.status_code, 200)
        self.assertEqual(arch_list.json()["exams"][0]["course"], "计算机网络")

        proctor_log = self.client.get(
            f"/api/exams-enhanced/archive/{self.exam_id}/proctor-log",
            headers=t_headers,
        )
        self.assertEqual(proctor_log.status_code, 200)
        self.assertEqual(proctor_log.json()["events"][0]["student_name"], "考生一")


if __name__ == "__main__":
    unittest.main()
