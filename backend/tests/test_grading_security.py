import unittest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.deps import create_token
from app.models import Course, Exam, ExamSession, Paper, PaperQuestion, Question, StudentAnswer, User
from app.routers import assessment_report, grading


class GradingAndAssessmentSecurityTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(engine)
        self.SessionLocal = sessionmaker(bind=engine)

        app = FastAPI()
        app.include_router(grading.router)
        app.include_router(assessment_report.router)

        def override_get_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(app)

        with self.SessionLocal() as db:
            teacher = User(username="t1", name="陈老师", role="teacher", status="active")
            teacher.set_password("pass123")
            s1 = User(username="s1", name="学生甲", role="student", status="active")
            s1.set_password("pass123")
            s2 = User(username="s2", name="学生乙", role="student", status="active")
            s2.set_password("pass123")
            db.add_all([teacher, s1, s2])
            db.flush()

            course = Course(code="CS301", name="人工智能导论", teacher_id=teacher.id)
            db.add(course)
            db.flush()

            q = Question(
                course_id=course.id,
                type="oral",
                subject="口语理解",
                stem="请用英语总结算法复杂度",
                answer="Big-O notation",
                analysis="阐述时间复杂度上界",
                scoring_rubric={"fluency": 5},
            )
            paper = Paper(course_id=course.id, title="期末口语卷", total_score=10.0)
            db.add_all([q, paper])
            db.flush()
            db.add(PaperQuestion(paper_id=paper.id, question_id=q.id, order_index=1, score=10.0))

            exam1 = Exam(course_id=course.id, paper_id=paper.id, title="期末考试A", status="finished")
            exam2 = Exam(course_id=course.id, paper_id=paper.id, title="期末考试B", status="finished")
            db.add_all([exam1, exam2])
            db.flush()

            # Exam 1 sessions: active and submitted
            sess_active = ExamSession(exam_id=exam1.id, user_id=s1.id, status="in_progress")
            sess_graded = ExamSession(exam_id=exam1.id, user_id=s2.id, status="graded", final_score=85.0)
            # Exam 2 session reusing same question, should not pollute exam1 stats
            sess_other_exam = ExamSession(exam_id=exam2.id, user_id=s1.id, status="graded", final_score=40.0)
            db.add_all([sess_active, sess_graded, sess_other_exam])
            db.flush()

            db.add(StudentAnswer(session_id=sess_active.id, question_id=q.id, answer="draft"))
            db.add(StudentAnswer(session_id=sess_graded.id, question_id=q.id, answer="Big-O", is_correct=True, final_score=9.0))
            db.add(StudentAnswer(session_id=sess_other_exam.id, question_id=q.id, answer="wrong", is_correct=False, final_score=2.0))
            db.commit()

            self.teacher_token = create_token(teacher)
            self.s1_token = create_token(s1)
            self.s2_token = create_token(s2)
            self.active_sid = sess_active.id
            self.graded_sid = sess_graded.id
            self.exam1_id = exam1.id
            self.question_id = q.id

    def _auth(self, token: str) -> dict:
        return {"Authorization": f"Bearer {token}"}

    def test_in_progress_session_detail_hides_solution_from_student(self):
        resp = self.client.get(
            f"/api/grading/session/{self.active_sid}/detail",
            headers=self._auth(self.s1_token),
        )
        self.assertEqual(resp.status_code, 200)
        item = resp.json()["items"][0]
        self.assertEqual(item["answer"], "")
        self.assertEqual(item["analysis"], "")
        self.assertEqual(item["scoring_rubric"], {})

        # Graded session shows solution to owner
        graded_resp = self.client.get(
            f"/api/grading/session/{self.graded_sid}/detail",
            headers=self._auth(self.s2_token),
        )
        self.assertEqual(graded_resp.status_code, 200)
        self.assertEqual(graded_resp.json()["items"][0]["answer"], "Big-O notation")

    def test_oral_transcript_blocks_idor_and_submitted_tampering(self):
        # Student 2 cannot overwrite Student 1's transcript
        idor = self.client.post(
            f"/api/grading/session/{self.active_sid}/oral-transcript",
            json={"question_id": self.question_id, "transcript": "hacked"},
            headers=self._auth(self.s2_token),
        )
        self.assertEqual(idor.status_code, 403)

        # Student 2 cannot tamper with already-graded session
        tamper = self.client.post(
            f"/api/grading/session/{self.graded_sid}/oral-transcript",
            json={"question_id": self.question_id, "transcript": "late-edit"},
            headers=self._auth(self.s2_token),
        )
        self.assertEqual(tamper.status_code, 400)

        # Owner on in_progress session succeeds
        ok = self.client.post(
            f"/api/grading/session/{self.active_sid}/oral-transcript",
            json={"question_id": self.question_id, "transcript": "spoken answer", "duration": 12},
            headers=self._auth(self.s1_token),
        )
        self.assertEqual(ok.status_code, 200)

    def test_grading_and_assessment_reports_enforce_rbac_and_scope(self):
        s_headers = self._auth(self.s1_token)
        self.assertEqual(self.client.get(f"/api/grading/exam/{self.exam1_id}/report", headers=s_headers).status_code, 403)
        self.assertEqual(self.client.get(f"/api/grading/exam/{self.exam1_id}/export", headers=s_headers).status_code, 403)
        self.assertEqual(self.client.get(f"/api/assessment-report/exam/{self.exam1_id}/overview", headers=s_headers).status_code, 403)
        self.assertEqual(self.client.get(f"/api/assessment-report/exam/{self.exam1_id}/question-analysis", headers=s_headers).status_code, 403)
        self.assertEqual(self.client.post("/api/assessment-report/generate", json={"exam_id": self.exam1_id}, headers=s_headers).status_code, 403)

        t_headers = self._auth(self.teacher_token)
        report = self.client.get(f"/api/grading/exam/{self.exam1_id}/report", headers=t_headers)
        self.assertEqual(report.status_code, 200)
        data = report.json()
        self.assertEqual(data["course"], "人工智能导论")
        self.assertEqual(len(data["question_stats"]), 1)
        # Only exam1's submitted answer should be counted (not exam2's wrong answer)
        self.assertEqual(data["question_stats"][0]["total_count"], 1)
        self.assertEqual(data["question_stats"][0]["correct_count"], 1)

        csv_export = self.client.get(
            f"/api/grading/exam/{self.exam1_id}/export",
            params={"format": "csv"},
            headers=t_headers,
        )
        self.assertEqual(csv_export.status_code, 200)
        self.assertEqual(csv_export.json()["format"], "csv")

        assess = self.client.post(
            "/api/assessment-report/generate",
            json={"exam_id": self.exam1_id, "include_ai_analysis": True},
            headers=t_headers,
        )
        self.assertEqual(assess.status_code, 200)
        assess_body = assess.json()
        self.assertEqual(assess_body["overview"]["course_name"], "人工智能导论")
        self.assertEqual(assess_body["question_analysis"]["questions"][0]["question_type"], "oral")


if __name__ == "__main__":
    unittest.main()
